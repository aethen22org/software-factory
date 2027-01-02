package runner

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"software-factory/config"
	"software-factory/spawn"
)

const tick = "factory-scan.sh"
const daily = "daily-review-job.sh"
const tickRow = `{"name":"software-factory-tick","script":"factory-scan.sh","no_agent":true,"enabled":true}`
const dailyRow = `{"name":"software-factory-daily-review","script":"daily-review-job.sh","enabled":true}`

func put(t *testing.T, path, data string) {
	t.Helper()
	if err := config.WriteFile(path, []byte(data)); err != nil {
		t.Fatal(err)
	}
}

func watcherFixture(t *testing.T) (config.Config, string) {
	t.Helper()
	home := t.TempDir()
	for _, env := range []string{"FACTORY_REPO", "FACTORY_CONFIG", "FACTORY_STATE", "GITHUB_ACTIONS", "FACTORY_STAGE_WORKER"} {
		t.Setenv(env, "")
	}
	t.Setenv("HERMES_HOME", home)
	scripts := filepath.Join(home, "scripts")
	rt := filepath.Join(home, "runtime", "software-factory")
	put(t, filepath.Join(rt, "runner-compose.yml"), "services: {}")
	put(t, filepath.Join(scripts, "factory-config.yaml"), "gate_owner: owner\nci_repositories:\n  "+repository+": "+pin+"\n")
	for _, name := range []string{tick, daily} {
		put(t, filepath.Join(scripts, name), "")
	}
	cfg, err := config.Load(filepath.Join(rt, "bin", "factory"))
	if err != nil {
		t.Fatal(err)
	}
	jobs := filepath.Join(home, "cron", "jobs.json")
	put(t, jobs, `{"jobs":[`+tickRow+","+dailyRow+`]}`)
	return cfg, jobs
}

func TestInstalledLauncher(t *testing.T) {
	cfg, jobs := watcherFixture(t)
	if ActiveJob(cfg, "daily-review.py") || !ActiveJob(cfg, tick) || !ActiveJob(cfg, daily) {
		t.Fatal("unexpected active cron")
	}
	if !strings.HasPrefix(composeFile(cfg, true), cfg.Home) {
		t.Fatal("wrong compose")
	}
	if err := Touch(cfg, "unexpected"); err != nil {
		t.Fatal(err)
	}
	if startManager(cfg) == nil || spawn.DetachedAttr() == nil {
		t.Fatal("started non-installed executable")
	}
	calls := 0
	renew := func() error { return touch(cfg, tick, func() error { calls++; return nil }) }
	if err := renew(); err != nil || !leaseValid(cfg) {
		t.Fatal(err)
	}
	if err := config.WithLock(lockPath(cfg), 0, renew); err != nil || calls != 1 {
		t.Fatal(err, calls)
	}
	if err := renew(); err != nil || calls != 2 {
		t.Fatal(err, calls)
	}
	t.Setenv("GITHUB_ACTIONS", "true")
	if leaseValid(cfg) {
		t.Fatal("CI must not start a runner manager")
	}
	t.Setenv("GITHUB_ACTIONS", "")
	for _, doc := range []string{"unreadable", `{"jobs":[` + dailyRow + `]}`, `{"jobs":[` + tickRow + "," + tickRow + `]}`,
		`{"jobs":[` + strings.Replace(tickRow, `"no_agent":true`, `"no_agent":false`, 1) + `]}`,
		`{"jobs":[` + strings.Replace(tickRow, `"script"`, `"monitor_script"`, 1) + `]}`,
		`{"jobs":[` + strings.Replace(tickRow, `"script"`, `"monitor_script":"old.sh","script"`, 1) + `]}`,
		`{"jobs":[` + strings.Replace(tickRow, "true", `true,"state":"paused"`, 1) + `]}`} {
		put(t, jobs, doc)
		if leaseValid(cfg) {
			t.Fatal("active lease on disabled job", doc)
		}
	}
}

func TestLeaseExpiryAndPinUpdate(t *testing.T) {
	cfg, _ := watcherFixture(t)
	for _, ago := range []time.Duration{lease + time.Second, -time.Hour} {
		beat := heartbeat{float64(time.Now().Add(-ago).Unix()), daily}
		if err := config.WriteJSON(beatPath(cfg), beat); err != nil || leaseValid(cfg) {
			t.Fatal(err)
		}
	}
	failure := errors.New("outage")
	err := touch(cfg, tick, func() error { return failure })
	if !errors.Is(err, failure) || !leaseValid(cfg) {
		t.Fatal(err)
	}
	put(t, cfg.File, "gate_owner: owner\nci_repositories:\n  "+repository+": "+strings.Repeat("a", 64)+"\n")
	if leaseValid(cfg) {
		t.Fatal("stale pin")
	}
	put(t, cfg.File, "wrong: config")
	if leaseValid(cfg) {
		t.Fatal("unreadable config")
	}
	if err := os.Remove(cfg.File); err != nil || leaseValid(cfg) {
		t.Fatal(err)
	}
}

func TestRetireCanceledQueue(t *testing.T) {
	m, page := runnerFixture(t)
	page[runnerPath(37)] = `{"busy":false}`
	if m.idle(37) {
		t.Fatal("job waiting")
	}
	page[running] = emptyQueue
	if !m.idle(37) {
		t.Fatal("canceled job still holds the listener")
	}
	page[runnerPath(37)] = `{"busy":true}`
	if m.idle(37) {
		t.Fatal("job running")
	}
}

func TestOnlyRetireConfirmedIdle(t *testing.T) {
	m, _ := runnerFixture(t)
	m.mode = "factory"
	ticks := make(chan time.Time, 4)
	done := make(chan error, 1)
	for range cap(ticks) {
		ticks <- time.Now()
	}
	count := 0
	m.request = func(_, path string, _ any, out any) error {
		if path != runnerPath(37) {
			t.Fatal(path)
		}
		count++
		switch count {
		case 1:
			return errors.New("offline")
		case 2:
			return nil
		case 3:
			return json.Unmarshal([]byte(`{"busy":true}`), out)
		default:
			return json.Unmarshal([]byte(`{"busy":false}`), out)
		}
	}
	if err := m.wait(37, done, ticks); err != nil || count != 4 {
		t.Fatal(err, count)
	}
	failure := errors.New("active job failed")
	done <- failure
	if err := m.wait(37, done, ticks); !errors.Is(err, failure) {
		t.Fatal(err)
	}
	m.mode = "smoke"
	if stop, err := m.retire(37, 30); !stop || err == nil {
		t.Fatal("smoke failed to stop")
	}
	m.request = func(_, path string, _ any, out any) error { return json.Unmarshal([]byte(`{"status":"online"}`), out) }
	if stop, err := m.retire(37, 1); !stop || err != nil {
		t.Fatal(err)
	}
}
