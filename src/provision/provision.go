// Package provision installs missing host prerequisites from reviewed package IDs.
// Issue text, PRs and workflow inputs are never package sources.
package provision

import (
	"errors"
	"fmt"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strings"

	"software-factory/config"
	"software-factory/runner"
)

const apt = "apt-get"

var packageID = regexp.MustCompile("^[A-Za-z0-9][A-Za-z0-9._+-]{0,100}$")
var errDenied = errors.New("provisioning requires an installed, enabled factory job or a trusted operator checkout")

func request(manager, id string) []string {
	if !packageID.MatchString(id) {
		return nil
	}
	switch manager {
	case "winget":
		return []string{"install", "--id", id, "--exact", "--source", "winget", "--silent", "--disable-interactivity"}
	case "choco":
		return []string{"install", id, "--yes", "--no-progress"}
	case "scoop":
		return []string{"install", id}
	case apt:
		return []string{"-y", "--no-install-recommends", "install", id}
	}
	return nil
}
func managers(platform string) []string {
	switch platform {
	case "windows":
		return []string{"winget", "scoop", "choco"}
	case "linux":
		return []string{apt}
	}
	return nil
}
func executable(name string) string {
	binary, err := exec.LookPath(name)
	cwd, _ := os.Getwd()
	if err != nil || !filepath.IsAbs(binary) || strings.EqualFold(filepath.Dir(binary), cwd) {
		return ""
	}
	return binary
}
func install(name string, args []string) error {
	binary := executable(name)
	if binary == "" {
		return fmt.Errorf("package manager %s unavailable", name)
	}
	var cmd *exec.Cmd
	switch name {
	case "choco":
		cmd = exec.Command("choco")
	case "winget":
		cmd = exec.Command("winget")
	case "scoop":
		cmd = exec.Command("scoop")
	case apt:
		cmd = exec.Command("apt-get")
	default:
		return errDenied
	}
	if cmd.Path != binary {
		return errDenied
	}
	cmd.Args = append(cmd.Args, args...)
	cmd.Stdout, cmd.Stderr = os.Stderr, os.Stderr
	cmd.Env = append(os.Environ(), "DEBIAN_FRONTEND=noninteractive")
	return cmd.Run()
}

type system struct {
	platform string
	find     func(string) string
	install  func(string, []string) error
}

func (s system) ensure(name string, sources map[string]any, allow bool) error {
	if !packageID.MatchString(name) {
		return errors.New("invalid host command name")
	}
	if s.find(name) != "" {
		return nil
	}
	if !allow {
		return fmt.Errorf("missing %s", name)
	}
	for _, manager := range managers(s.platform) {
		id, _ := sources[manager].(string)
		args := request(manager, id)
		if args == nil || s.find(manager) == "" {
			continue
		}
		err := s.install(manager, args)
		if s.find(name) != "" {
			return nil
		}
		if err == nil {
			return fmt.Errorf("%s installed %s, restart Hermes to refresh PATH", manager, name)
		}
	}
	return fmt.Errorf("cannot provision %s with available package managers and current permissions", name)
}
func (s system) check(c config.Config, allow bool) error {
	packages, ok := c.Raw["host_packages"].(map[string]any)
	if !ok || len(packages) == 0 {
		return errors.New("host_packages configuration missing")
	}
	var problems []error
	for _, name := range slices.Sorted(maps.Keys(packages)) {
		ids, _ := packages[name].(map[string]any)
		if err := s.ensure(name, ids, allow); err != nil {
			problems = append(problems, err)
		}
	}
	return errors.Join(problems...)
}
func trusted() bool {
	for _, key := range []string{"GITHUB_ACTIONS", "CI", "FACTORY_STAGE_WORKER", "FACTORY_AUDIT"} {
		if os.Getenv(key) != "" {
			return false
		}
	}
	return true
}
func prepare(c config.Config) error {
	return config.WithLock(filepath.Join(c.State, "provision.lock"), 0, func() error {
		return (system{runtime.GOOS, executable, install}).check(c, true)
	})
}
func ForJob(c config.Config, script string) error {
	if !trusted() || !runner.ActiveJob(c, script) {
		return errDenied
	}
	return prepare(c)
}
func Run(c config.Config, args []string) error {
	if len(args) != 1 {
		return errors.New("expected --check or --install")
	}
	switch args[0] {
	case "--check":
		return (system{runtime.GOOS, executable, install}).check(c, false)
	case "--install":
		root, err := os.Getwd()
		if err != nil || !trusted() || c.Installed || os.Getenv("HERMES_SESSION_ID") != "" || root != c.Root || c.File != filepath.Join(root, "config.yaml") {
			return errDenied
		}
		if stat, err := os.Stat(filepath.Join(root, ".git")); err != nil || !stat.IsDir() {
			return errDenied
		}
		return prepare(c)
	default:
		return errors.New("expected --check or --install")
	}
}
