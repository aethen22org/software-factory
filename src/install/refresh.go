package install

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"

	"software-factory/config"
	"software-factory/provision"
	"software-factory/runner"
	"software-factory/spawn"
	"software-factory/version"
)

const refreshFile = "runtime-refresh.sha"

var ErrRefreshCopy = errors.New("resume from a private copy of the installed monitor")

// QueueRefresh persists the confirmed tip before the scanner retires its landing.
func QueueRefresh(cfg config.Config, sha string) error {
	if !cfg.Installed || !objectID.MatchString(sha) || config.WorkerContext(cfg) {
		return errors.New("invalid factory release request")
	}
	return config.WriteFile(filepath.Join(cfg.State, refreshFile), []byte(sha))
}

// ResumeRefresh runs instead of a normal tick until the installed release is
// verified. Leave the marker in place on every failure, including a stale build.
func ResumeRefresh(cfg config.Config, exe string) (bool, error) {
	path := filepath.Join(cfg.State, refreshFile)
	helper := strings.HasPrefix(filepath.Base(exe), ".factory-refresh-")
	if _, err := os.Lstat(path); errors.Is(err, os.ErrNotExist) {
		return helper, nil // a concurrent tick may have already finished
	}
	if config.WorkerContext(cfg) || !runner.ActiveJob(cfg, "factory-scan.sh") || config.Redirected(exe) {
		return true, errors.New("runtime refresh requires the enabled installed tick")
	}
	if filepath.Base(exe) == version.Binary() {
		return true, ErrRefreshCopy
	}
	if !helper {
		return true, errors.New("unexpected runtime refresh executable")
	}
	// A running Docker watcher may still hold the previous image. Do not
	// interrupt it or renew its lease. The next enabled tick will retry.
	err := config.WithLock(filepath.Join(cfg.State, "runner-manager.lock"), 0, func() error {
		return config.WithLock(filepath.Join(cfg.State, "scan.lock"), 0, func() error {
			return refresh(cfg, path)
		})
	})
	if errors.Is(err, config.ErrLocked) {
		return true, nil
	}
	return true, err
}

func refresh(cfg config.Config, path string) error {
	if config.Redirected(cfg.State) || config.Redirected(path) {
		return errors.New("redirected factory release request")
	}
	raw, err := os.ReadFile(filepath.Clean(path))
	sha := string(raw)
	if err != nil || !objectID.MatchString(sha) {
		return errors.New("invalid factory release marker")
	}
	repo := repository(cfg.Root)
	url, err := repo.git("remote", "get-url", "--all", "origin")
	if err != nil || !factoryOrigin.MatchString(url) {
		return errors.New("runtime refresh requires the factory origin")
	}
	if err = repo.fastForward(cfg, sha); err != nil {
		return err
	}
	if err = buildAndSync(cfg, sha); err != nil {
		return err
	}
	return os.Remove(path)
}

func (repo repository) fastForward(cfg config.Config, sha string) error {
	branch, err := repo.git("symbolic-ref", "--short", "HEAD")
	if err != nil || branch != mainBranch {
		return errors.New("runtime refresh requires main")
	}
	status, err := repo.git("status", "--porcelain", "--untracked-files=all")
	if err != nil || status != "" {
		return errors.New("runtime refresh requires a clean checkout")
	}
	if _, err = repo.git("fetch", "origin", "refs/heads/main"); err != nil {
		return err
	}
	if tip, err := repo.remote(); err != nil || tip != sha {
		return errors.New("confirmed merge differs from the remote default branch")
	}
	if _, err = repo.git("merge", "--ff-only", sha); err != nil {
		return err
	}
	if tip, _, err := repo.source(cfg, false); err != nil || tip != sha {
		return errors.New("checkout does not match the confirmed factory merge")
	}
	status, err = repo.git("status", "--porcelain", "--untracked-files=all", "--ignored", "--", "src")
	if err != nil || status != "" {
		return errors.New("unmerged or unreadable Go source tree")
	}
	return nil
}

func buildAndSync(cfg config.Config, sha string) error {
	sdk := provision.GoSDK(cfg.Root)
	bin := filepath.Join(cfg.Root, "bin", version.Binary())
	if sdk == "" || config.Redirected(filepath.Dir(bin)) || config.Redirected(bin) {
		return errors.New("missing Go SDK or redirected build output")
	}
	env := append(os.Environ(), "PATH="+provision.WorkerPath(cfg.Root), "GOWORK=off", "GOFLAGS=",
		"FACTORY_CONFIG=", "FACTORY_REPO=", "FACTORY_ORCHESTRATOR=", "FACTORY_MERGED_SHA="+sha)
	run := func(cmd *exec.Cmd) error {
		cmd.Dir, cmd.Env = cfg.Root, env
		if err := cmd.Run(); err != nil {
			return fmt.Errorf("factory refresh %s failed: %w", strings.Join(cmd.Args, " "), err)
		}
		return nil
	}
	// GoSDK accepts only Go on PATH or the factory's own local installation.
	args := []string{"-C", "src", "run", "-mod=readonly", "./cmd/build"}
	build := spawn.NoConsole(exec.Command("go", args...))
	if build.Path != sdk {
		if runtime.GOOS == "windows" {
			build = spawn.NoConsole(exec.Command("./state/tools/go/bin/go.exe", args...))
		} else {
			build = spawn.NoConsole(exec.Command("./state/tools/go/bin/go", args...))
		}
		if filepath.Join(cfg.Root, build.Path) != sdk {
			return errors.New("unexpected compiler location")
		}
	}
	if err := run(build); err != nil {
		return err
	}
	verify := spawn.NoConsole(exec.Command("./bin/factory", "version", "--check"))
	sync := spawn.NoConsole(exec.Command("./bin/factory", "sync-runtime"))
	if runtime.GOOS == "windows" {
		verify = spawn.NoConsole(exec.Command("./bin/factory.exe", "version", "--check"))
		sync = spawn.NoConsole(exec.Command("./bin/factory.exe", "sync-runtime"))
	}
	if err := run(verify); err != nil {
		return err
	}
	env = append(env, "FACTORY_ORCHESTRATOR=1")
	return run(sync)
}

// apply only succeeds after persisting the SHA in the sync receipt. Reuse
// the --check plan to confirm every managed file, including the marker,
// without treating user-owned cron settings as installable drift.
func verifyRefresh(cfg config.Config, sha string) error {
	r, err := load(cfg, true, true)
	if err != nil {
		return err
	}
	if r.sha != sha || len(r.diagnostics)+len(r.updates)+len(r.blockers)+len(r.retire) != 0 {
		return errors.New("runtime still differs from the confirmed merge")
	}
	return nil
}
