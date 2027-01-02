package main

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"software-factory/config"
	"software-factory/install"
	"software-factory/version"
)

// The temporary installed executable echoes exactly what Bash passed to it.
func TestMain(m *testing.M) {
	name := filepath.Base(os.Args[0])
	if name == version.Binary() && os.Getenv("FACTORY_TEST_HANDOFF") == "1" {
		os.Exit(75)
	}
	if name == version.Binary() || strings.HasPrefix(name, ".factory-refresh-") {
		fmt.Println(strings.Join(os.Args[1:], " "))
		os.Exit(6)
	}
	os.Exit(m.Run())
}

func TestCronLaunchers(t *testing.T) {
	if runtime.GOOS == "windows" {
		// The Windows system bash command opens WSL instead of Git Bash.
		git, err := exec.LookPath("git")
		if err != nil {
			t.Fatal(err)
		}
		t.Setenv("PATH", filepath.Join(filepath.Dir(git), "..", "bin")+";"+os.Getenv("PATH"))
	}
	home := filepath.Join(t.TempDir(), "test profile")
	bin := filepath.Join(home, "runtime", "software-factory", "bin")
	if err := os.MkdirAll(bin, 0700); err != nil {
		t.Fatal(err)
	}
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	if err = os.Link(exe, filepath.Join(bin, version.Binary())); err != nil {
		t.Fatal(err)
	}
	for name, cmd := range map[string]*exec.Cmd{
		"factory-scan": exec.Command("bash", "--", "scripts/factory-scan.sh"),
		dailyJob:       exec.Command("bash", "--", "scripts/daily-review-job.sh"),
	} {
		source := filepath.Join("cron", name+".sh")
		data, err := os.ReadFile(filepath.Clean(source))
		if err != nil {
			t.Fatal(err)
		}
		script := filepath.Join(home, "scripts", name+".sh")
		if err = config.WriteFile(script, data); err != nil {
			t.Fatal(err)
		}
		cmd.Dir = home
		out, err := cmd.CombinedOutput()
		want := name
		if name == "factory-scan" {
			want += " --monitor"
		}
		if err == nil || cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != 6 || strings.TrimSpace(string(out)) != want {
			t.Fatalf("%s: %s (%v)", name, out, err)
		}
	}
	t.Setenv("FACTORY_TEST_HANDOFF", "1")
	cmd := exec.Command("bash", "--", "scripts/factory-scan.sh")
	cmd.Dir = home
	out, err := cmd.CombinedOutput()
	if err == nil || cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != 6 || strings.TrimSpace(string(out)) != "factory-scan --monitor" {
		t.Fatalf("release handoff: %s (%v)", out, err)
	}
	files, err := os.ReadDir(bin)
	if err != nil || len(files) != 1 || files[0].Name() != version.Binary() {
		t.Fatalf("handoff left unexpected files: %v (%v)", files, err)
	}
}

// Exercise the installed configuration, version check, pause switch, package
// check and watcher lease together, without starting a job or touching a profile.
func TestInstalledDailyEntry(t *testing.T) {
	for _, key := range []string{"FACTORY_STATE", "FACTORY_STAGE_WORKER", "FACTORY_DAILY", "CI", "GITHUB_ACTIONS", "FACTORY_AUDIT"} {
		t.Setenv(key, "")
	}
	home, root := t.TempDir(), t.TempDir()
	t.Chdir(root)
	t.Setenv("HERMES_HOME", filepath.ToSlash(home))
	t.Setenv("FACTORY_REPO", filepath.ToSlash(root))
	t.Setenv("FACTORY_CONFIG", filepath.ToSlash(filepath.Join(root, "config.yaml")))
	rt := filepath.Join(home, "runtime", "software-factory")
	exe := filepath.Join(rt, "bin", version.Binary())
	put := func(name, data string) {
		t.Helper()
		if err := config.WriteFile(name, []byte(data)); err != nil {
			t.Fatal(err)
		}
	}
	marker := "owners: {}\npaths:\n  repo_root: '" + filepath.ToSlash(root) + "'\nhost_packages:\n  git: {}\nci_repositories:\n  aethen22org/software-factory: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
	markerPath := filepath.Join(home, "scripts", "factory-config.yaml")
	put(markerPath, marker)
	put(filepath.Join(root, "config.yaml"), "gate_owner: local\n")
	put(filepath.Join(home, "scripts", "daily-review-job.sh"), "")
	put(filepath.Join(rt, "runner-compose.yml"), "services: {}")
	put(filepath.Join(root, "src", "version", "VERSION"), version.Number())
	old, action := version.Source, commands[dailyJob]
	t.Cleanup(func() { version.Source, commands[dailyJob] = old, action })
	_, digest, err := version.Inputs(root)
	if err != nil {
		t.Fatal(err)
	}
	version.Source = digest
	calls := 0
	commands[dailyJob] = func(c config.Config, _ []string) error {
		if os.Getenv("FACTORY_DAILY") != "1" || !c.Installed || c.Root != root || c.File != markerPath {
			t.Fatal("wrong daily context")
		}
		calls++
		return nil
	}
	jobs := filepath.Join(home, "cron", "jobs.json")
	put(jobs, `{"jobs":[{"name":"software-factory-daily-review","script":"daily-review-job.sh","state":"paused","enabled":false}]}`)
	if run(exe, []string{dailyJob}) == nil || calls != 0 {
		t.Fatal("ran paused cron")
	}
	put(jobs, `{"jobs":[{"name":"software-factory-daily-review","script":"daily-review-job.sh","state":"scheduled","enabled":true}]}`)
	state := filepath.Join(root, "state")
	err = config.WithLock(filepath.Join(state, "runner-manager.lock"), 0, func() error { return run(exe, []string{dailyJob}) })
	if err != nil || calls != 1 {
		t.Fatal(calls, err)
	}
	for _, path := range []string{"provision.lock", "runner-manager.heartbeat"} {
		if _, err := os.Stat(filepath.Join(state, path)); err != nil {
			t.Fatal(err)
		}
	}
	put(filepath.Join(root, "src", "edit.go"), "package main")
	if run(exe, []string{dailyJob}) == nil || calls != 1 {
		t.Fatal("ran stale cron")
	}
	// A pending self-merge can recover even when the checkout has advanced
	// past the installed binary, but only on the enabled scanner's next tick.
	args := []string{"factory-scan", "--monitor"}
	put(filepath.Join(state, "runtime-refresh.sha"), strings.Repeat("a", 40))
	put(filepath.Join(home, "scripts", "factory-scan.sh"), "")
	if err := run(exe, args); err == nil || errors.Is(err, install.ErrRefreshCopy) {
		t.Fatal("inactive tick attempted a release", err)
	}
	put(jobs, `{"jobs":[{"name":"software-factory-tick","script":"factory-scan.sh","no_agent":true,"enabled":true}]}`)
	if err := run(exe, args); !errors.Is(err, install.ErrRefreshCopy) {
		t.Fatal("stale tick could not request release handoff", err)
	}
	helper := filepath.Join(rt, "bin", ".factory-refresh-test.exe")
	put(helper, "temporary copy")
	for _, lock := range []string{"runner-manager.lock", "scan.lock"} {
		err := config.WithLock(filepath.Join(state, lock), 0, func() error { return run(helper, args) })
		if err != nil {
			t.Fatal("refresh must wait for", lock, err)
		}
	}
	if err := run(helper, args); err == nil || !strings.Contains(err.Error(), "factory origin") {
		t.Fatal("refresh did not retry after lock release", err)
	}
	t.Setenv("FACTORY_STAGE_WORKER", "1")
	if err := run(exe, args); err == nil || errors.Is(err, install.ErrRefreshCopy) {
		t.Fatal("worker requested a release", err)
	}
}
