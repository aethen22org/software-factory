package runner

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"time"

	"software-factory/config"
	"software-factory/spawn"
	"software-factory/workflow"
)

const lease = 150 * time.Second

type heartbeat struct {
	At     float64 `json:"at"`
	Script string  `json:"script"`
}

type cronJob struct {
	Name, State, Script string
	Monitor             string `json:"monitor_script"`
	Enabled             bool
}

func enabled(path, script string) bool {
	data, err := os.ReadFile(filepath.Clean(path))
	var store struct{ Jobs []cronJob }
	if err != nil || json.Unmarshal(data, &store) != nil {
		return false
	}
	name := "software-factory-tick"
	if script == "daily-review-job.sh" {
		name = "software-factory-daily-review"
	}
	count := 0
	for _, job := range store.Jobs {
		if job.Name != name {
			continue
		}
		count++
		actual := job.Monitor
		if name == "software-factory-daily-review" {
			actual = job.Script
		}
		if !job.Enabled || job.State == "paused" || actual != script {
			return false
		}
	}
	return count == 1
}

func composeFile(cfg config.Config, installed bool) string {
	if installed {
		return filepath.Join(cfg.Home, "runtime", "software-factory", "runner-compose.yml")
	}
	return filepath.Join(cfg.Root, "runtime", "runner-compose.yml")
}

func installedFiles(cfg config.Config, script string) bool {
	if !cfg.Installed || cfg.Scripts != filepath.Join(cfg.Home, "scripts") || cfg.File != filepath.Join(cfg.Scripts, "factory-config.yaml") {
		return false
	}
	if _, err := os.Lstat(filepath.Join(cfg.Home, ".git")); !errors.Is(err, os.ErrNotExist) {
		return false
	}
	jobs := filepath.Join(cfg.Home, "cron", "jobs.json")
	compose := composeFile(cfg, true)
	dirs := []string{cfg.Home, cfg.Scripts, filepath.Dir(jobs), filepath.Join(cfg.Home, "runtime"), filepath.Dir(compose), cfg.Bin}
	for _, dir := range dirs {
		if config.Redirected(dir) {
			return false
		}
	}
	for _, path := range []string{jobs, cfg.File, filepath.Join(cfg.Scripts, script), compose} {
		info, err := os.Lstat(path)
		if err != nil || !info.Mode().IsRegular() || config.Redirected(path) {
			return false
		}
	}
	return enabled(jobs, script)
}

// ActiveJob verifies the installed profile, source job and pinned caller.
func ActiveJob(cfg config.Config, script string) bool {
	if script != "factory-scan.sh" && script != "daily-review-job.sh" {
		return false
	}
	if os.Getenv("GITHUB_ACTIONS") != "" || os.Getenv("FACTORY_STAGE_WORKER") != "" || !installedFiles(cfg, script) {
		return false
	}
	// Reload only through the config package. Retire a watcher after a pin update
	// even if the previous watcher is still serving a job.
	fresh, err := config.Load(filepath.Join(cfg.Bin, "factory"))
	if err != nil || fresh.File != cfg.File || !fresh.Installed {
		return false
	}
	pin, err := workflow.Pin(fresh, repository)
	if err != nil {
		return false
	}
	expected, err := workflow.Pin(cfg, repository)
	return err == nil && expected == pin
}

func beatPath(cfg config.Config) string { return filepath.Join(cfg.State, "runner-manager.heartbeat") }
func lockPath(cfg config.Config) string { return filepath.Join(cfg.State, "runner-manager.lock") }

func leaseValid(cfg config.Config) bool {
	if config.Redirected(beatPath(cfg)) {
		return false
	}
	data, err := os.ReadFile(beatPath(cfg))
	var beat heartbeat
	if err != nil || json.Unmarshal(data, &beat) != nil {
		return false
	}
	age := float64(time.Now().Unix()) - beat.At
	return age >= 0 && age <= lease.Seconds() && ActiveJob(cfg, beat.Script)
}

// Touch renews the lease even if the manager is busy. The next enabled tick
// retries any startup failure, and no credentials cross the process boundary.
func Touch(cfg config.Config, script string) error {
	return touch(cfg, script, func() error { return startManager(cfg) })
}

func touch(cfg config.Config, script string, start func() error) error {
	if !ActiveJob(cfg, script) {
		return nil
	}
	if err := config.WriteJSON(beatPath(cfg), heartbeat{float64(time.Now().Unix()), script}); err != nil {
		return err
	}
	err := config.WithLock(lockPath(cfg), 0, start)
	if errors.Is(err, config.ErrLocked) {
		return nil
	}
	return err
}

func startManager(cfg config.Config) error {
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	if filepath.Dir(exe) != cfg.Bin || config.Redirected(exe) {
		return errors.New("expected installed factory executable")
	}
	null, err := os.OpenFile(os.DevNull, os.O_RDWR, 0)
	if err != nil {
		return err
	}
	defer null.Close()
	proc, err := os.StartProcess(exe, []string{exe, "runner-manager", "--factory"}, &os.ProcAttr{
		Dir: cfg.Scripts, Files: []*os.File{null, null, null}, Sys: spawn.DetachedAttr(),
	})
	if err != nil {
		return err
	}
	return proc.Release()
}
