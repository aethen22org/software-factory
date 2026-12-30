package runner

import (
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"testing"
	"time"

	"software-factory/config"
	"software-factory/spawn"
)

// The detached child is this test binary. It acquires the same lock as the
// manager and waits for a pause in the temporary profile. No GitHub or Docker.
func TestMain(m *testing.M) {
	launch := slices.Equal(os.Args[1:], []string{"launch-manager"})
	if os.Getenv("FACTORY_WATCH_FIXTURE") == "1" && (launch || slices.Equal(os.Args[1:], []string{"runner-manager", "--factory"})) {
		if err := simulateManager(launch); err != nil {
			os.Exit(1)
		}
		os.Exit(0)
	}
	os.Exit(m.Run())
}

func simulateManager(launch bool) error {
	path := filepath.Join(os.Getenv("HERMES_HOME"), "runtime", "software-factory", "bin", "factory")
	cfg, err := config.Load(path)
	if err != nil {
		return err
	}
	if launch {
		cfg.Bin = filepath.Dir(os.Args[0])
		return startManager(cfg)
	}
	return config.WithLock(lockPath(cfg), 2*time.Second, func() error {
		if err := config.WriteFile("started", []byte("ok")); err != nil {
			return err
		}
		deadline := time.Now().Add(10 * time.Second)
		for leaseValid(cfg) && time.Now().Before(deadline) {
			time.Sleep(10 * time.Millisecond)
		}
		return config.WriteFile("paused", []byte("ok"))
	})
}

func TestDetachedManager(t *testing.T) {
	cfg, jobs := watcherFixture(t)
	t.Setenv("FACTORY_WATCH_FIXTURE", "1")
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	// Wait for the launcher to exit before checking that its child still
	// holds the lock and reacts to a pause in the temporary profile.
	starts := 0
	start := func() error {
		starts++
		return spawn.NoConsole(&exec.Cmd{Path: exe, Args: []string{exe, "launch-manager"}}).Run()
	}
	await := func(marker string) {
		t.Helper()
		path := filepath.Join(cfg.Scripts, marker)
		for range 500 {
			if _, err := os.Stat(path); err == nil {
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
		t.Fatalf("detached manager did not signal %s", marker)
	}
	if err = touch(cfg, tick, start); err != nil {
		t.Fatal(err)
	}
	await("started")
	if err = touch(cfg, tick, start); err != nil || starts != 1 {
		t.Fatal("duplicate startup", starts, err)
	}
	put(t, jobs, `{"jobs":[]}`)
	await("paused")
	if err = config.WithLock(lockPath(cfg), 2*time.Second, func() error { return nil }); err != nil {
		t.Fatal(err)
	}
	if err = touch(cfg, tick, start); err != nil || starts != 1 {
		t.Fatal("restarted after pause", starts, err)
	}
}
