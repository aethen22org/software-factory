// Package provision installs missing host prerequisites from reviewed package IDs.
// Issue text, PRs and workflow inputs are never package sources.
package provision

import (
	"debug/buildinfo"
	"errors"
	"fmt"
	"go/version"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strconv"
	"strings"

	"software-factory/config"
	"software-factory/runner"
	"software-factory/spawn"
)

const (
	apt            = "apt-get"
	desktopCompose = "docker-compose"
)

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
		if strings.HasSuffix(id, "-") || strings.HasSuffix(id, "+") {
			return nil
		}
		return []string{"-y", "--no-remove", "--no-install-recommends", "install", id}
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

func host(c config.Config) system {
	return system{runtime.GOOS, func(name string) string {
		switch name {
		case "go":
			return goSDK(c.Root, executable(name))
		case desktopCompose:
			return compose(executable("docker"))
		}
		return executable(name)
	}, func(manager string, args []string) error {
		// Only the installed job reads the reviewed, synced package list.
		if c.Installed && manager == "winget" {
			args = append(args, "--accept-source-agreements", "--accept-package-agreements")
		}
		return install(manager, args)
	}}
}

func goSDK(root, path string) string {
	exe := "go"
	if runtime.GOOS == "windows" {
		exe += ".exe"
	}
	// Read build metadata without executing a local SDK from the checkout.
	local := filepath.Join(root, "state", "tools", "go", "bin", exe)
	for _, file := range []string{path, local} {
		if file == "" {
			continue
		}
		info, err := buildinfo.ReadFile(filepath.Clean(file))
		if err == nil && info.Path == "cmd/go" && version.Compare(info.GoVersion, "go1.26") >= 0 {
			return file
		}
	}
	return ""
}

// Compose is a Docker subcommand. A standalone docker-compose v1 binary
// cannot run the factory's Compose jobs.
func compose(docker string) string {
	if docker == "" {
		return ""
	}
	cmd := spawn.NoConsole(exec.Command("docker", "compose", "version", "--short"))
	if cmd.Path != docker {
		return ""
	}
	cmd.Env = packageEnv()
	out, err := cmd.Output()
	if err != nil || !supportedCompose(string(out)) {
		return ""
	}
	return docker
}

func supportedCompose(raw string) bool {
	s := strings.TrimPrefix(strings.TrimSpace(raw), "v")
	major, _, ok := strings.Cut(s, ".")
	n, err := strconv.Atoi(major)
	return ok && err == nil && n >= 2
}
func install(name string, args []string) error {
	binary := executable(name)
	if binary == "" {
		return fmt.Errorf("package manager %s unavailable", name)
	}
	var cmd *exec.Cmd
	switch name {
	case "choco":
		cmd = spawn.NoConsole(exec.Command("choco"))
	case "winget":
		cmd = spawn.NoConsole(exec.Command("winget"))
	case "scoop":
		cmd = spawn.NoConsole(exec.Command("scoop"))
	case apt:
		cmd = spawn.NoConsole(exec.Command("apt-get"))
	default:
		return errDenied
	}
	if cmd.Path != binary {
		return errDenied
	}
	cmd.Args = append(cmd.Args, args...)
	cmd.Env = packageEnv()
	return cmd.Run()
}

// Keep OS and package manager settings, without passing agent or GitHub credentials.
func packageEnv() []string {
	env := []string{"DEBIAN_FRONTEND=noninteractive", "GOTOOLCHAIN=local"}
	for _, k := range strings.Fields("PATH HOME USER USERNAME LANG TMPDIR TMP TEMP SYSTEMROOT WINDIR SYSTEMDRIVE COMSPEC PATHEXT USERPROFILE ALLUSERSPROFILE APPDATA LOCALAPPDATA PROGRAMDATA ProgramFiles ProgramFiles(x86) ProgramW6432 PSModulePath ChocolateyInstall SCOOP SCOOP_GLOBAL") {
		if v := os.Getenv(k); v != "" {
			env = append(env, k+"="+v)
		}
	}
	return env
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
		return fmt.Errorf("missing or incompatible %s", name)
	}
	if len(sources) == 0 {
		return fmt.Errorf("%s must already be on PATH", name)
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
			return fmt.Errorf("%s installed %s but the tool check still fails, verify its version and refresh the Hermes PATH", manager, name)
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
		if name == desktopCompose && s.find("docker") == "" {
			problems = append(problems, errors.New("docker compose requires Docker on PATH"))
			continue
		}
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
		return host(c).check(c, true)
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
		return host(c).check(c, false)
	case "--install":
		root, err := os.Getwd()
		if err != nil || !trusted() || c.Installed || os.Getenv("HERMES_SESSION_ID") != "" || os.Getenv("HERMES_CRON_SESSION") != "" || root != c.Root || c.File != filepath.Join(root, "config.yaml") {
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
