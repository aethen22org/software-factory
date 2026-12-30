package main

import (
	"os"
	"path/filepath"
	"testing"

	"software-factory/config"
	"software-factory/version"
)

// Exercise the installed configuration, version check, pause switch, package
// check and watcher lease together, without starting a job or touching a profile.
func TestInstalledDailyEntry(t *testing.T) {
	for _, key := range []string{"FACTORY_STATE", "FACTORY_STAGE_WORKER", "FACTORY_DAILY", "CI", "GITHUB_ACTIONS", "FACTORY_AUDIT"} {
		t.Setenv(key, "")
	}
	home, root := t.TempDir(), t.TempDir()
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
	put(filepath.Join(home, "scripts", "daily-review-job.py"), "")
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
	put(jobs, `{"jobs":[{"name":"software-factory-daily-review","script":"daily-review-job.py","state":"paused","enabled":false}]}`)
	if run(exe, []string{dailyJob}) == nil || calls != 0 {
		t.Fatal("ran paused cron")
	}
	put(jobs, `{"jobs":[{"name":"software-factory-daily-review","script":"daily-review-job.py","state":"scheduled","enabled":true}]}`)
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
}
