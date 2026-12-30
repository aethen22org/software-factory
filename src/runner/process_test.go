package runner

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"testing"
	"testing/synctest"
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

func waitForMarker(path string, timeout time.Duration) error {
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
			return err
		}
		time.Sleep(10 * time.Millisecond)
	}
	return &os.PathError{Op: "wait for marker", Path: path, Err: os.ErrDeadlineExceeded}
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
		if !leaseValid(cfg) {
			return errors.New("manager started without a valid lease")
		}
		if err := config.WriteFile("started", []byte("ok")); err != nil {
			return err
		}
		// On Windows an open reader can prevent the test from replacing
		// the heartbeat or jobs.json. Poll only the separate marker.
		if err := waitForMarker("jobs-updated", 10*time.Second); err != nil {
			return err
		}
		if leaseValid(cfg) {
			return errors.New("manager lease still valid after pause")
		}
		return config.WriteFile("paused", []byte("ok"))
	})
}

func TestManagerWaitsForJobsUpdate(t *testing.T) {
	cfg, jobs := watcherFixture(t)
	t.Chdir(cfg.Scripts)
	synctest.Test(t, func(t *testing.T) {
		if err := touch(cfg, tick, func() error { return nil }); err != nil {
			t.Fatal(err)
		}
		done := make(chan error, 1)
		go func() { done <- simulateManager(false) }()
		synctest.Wait() // The manager is asleep, so the write cannot race a read.
		put(t, jobs, `{"jobs":[]}`)
		// Withhold the update signal and let virtual time reach the deadline.
		if err := <-done; !errors.Is(err, os.ErrDeadlineExceeded) {
			t.Fatalf("expected timeout without the update signal, got %v", err)
		}
		if _, err := os.Stat("paused"); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("unexpected pause before the update signal: %v", err)
		}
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
	if err = touch(cfg, tick, start); err != nil {
		t.Fatal(err)
	}
	if err = waitForMarker(filepath.Join(cfg.Scripts, "started"), 5*time.Second); err != nil {
		t.Fatal(err)
	}
	if err = touch(cfg, tick, start); err != nil || starts != 1 {
		t.Fatal("duplicate startup", starts, err)
	}
	put(t, jobs, `{"jobs":[]}`)
	put(t, filepath.Join(cfg.Scripts, "jobs-updated"), "ok")
	if err = waitForMarker(filepath.Join(cfg.Scripts, "paused"), 5*time.Second); err != nil {
		t.Fatal(err)
	}
	if err = config.WithLock(lockPath(cfg), 2*time.Second, func() error { return nil }); err != nil {
		t.Fatal(err)
	}
	if err = touch(cfg, tick, start); err != nil || starts != 1 {
		t.Fatal("restarted after pause", starts, err)
	}
}
