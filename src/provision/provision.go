// Package provision maintains host prerequisites from reviewed package IDs.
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
	"time"

	"software-factory/config"
	"software-factory/progress"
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

func packageRequest(manager, id, name, path string) []string {
	args := request(manager, id)
	if args == nil {
		return nil
	}
	// Each major Node release has a different WinGet package ID. A stale
	// machine installation may not be registered under the requested ID.
	if path != "" && (manager != "winget" || name != "node") {
		switch manager {
		case "winget", "choco":
			args[0] = "upgrade"
		case "scoop":
			args[0] = "update"
		case apt:
			return append([]string{"--only-upgrade"}, args...)
		}
	}
	if manager == "winget" && id == userTools[name] {
		args = append(args, "--scope", "user")
	}
	return args
}

// Keep upgrades on the same manager as the existing shim.
func sourcesFor(platform, path string) []string {
	if platform == "windows" && path != "" {
		base := strings.ToLower(strings.ReplaceAll(path, "\\", "/"))
		switch {
		case strings.Contains(base, "/chocolatey/bin/"):
			return []string{"choco"}
		case strings.Contains(base, "/scoop/shims/"):
			return []string{"scoop"}
		default:
			return []string{"winget"}
		}
	}
	return managers(platform)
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
		return toolPath(name)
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
	minimum, _ := sources["minimum"].(string)
	if _, ok := sources["minimum"]; ok && (!versioned(name) || !version.IsValid("go"+minimum)) {
		return fmt.Errorf("invalid minimum version for %s", name)
	}
	path, problem := s.inspect(name, minimum)
	if problem == nil || !allow {
		return problem
	}
	if len(sources) == 0 {
		return fmt.Errorf("%s must already be on PATH", name)
	}
	// The Go and Compose probes return empty for both missing and
	// incompatible installations. Use an upgrade when a provider exists.
	if name == "go" {
		path = executable("go")
	} else if name == desktopCompose && s.platform == "windows" {
		path = s.find("docker")
	}
	return s.repair(name, minimum, path, sources, problem)
}

func (s system) repair(name, minimum, path string, sources map[string]any, problem error) error {
	for _, manager := range sourcesFor(s.platform, path) {
		id, _ := sources[manager].(string)
		args := packageRequest(manager, id, name, path)
		if args == nil || s.find(manager) == "" {
			continue
		}
		err := s.install(manager, args)
		_, problem = s.inspect(name, minimum)
		if problem == nil {
			return nil
		}
		if err == nil {
			return fmt.Errorf("%w after %s, verify the version and refresh the Hermes PATH", problem, manager)
		}
	}
	return fmt.Errorf("%w, cannot provision with available package managers and current permissions", problem)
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
		ids, ok := packages[name].(map[string]any)
		if !ok {
			return fmt.Errorf("invalid package sources for %s", name)
		}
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
func prepare(c config.Config, repo string) error {
	return config.WithLock(filepath.Join(c.State, "provision.lock"), 0, func() error {
		return maintain(c, host(c), repo)
	})
}

// Keep checking every run, but avoid starting a broken installer every minute.
// Manual operator requests bypass the cooldown.
func maintain(c config.Config, s system, repo string) error {
	file := "provision.failed"
	if repo != "" {
		file = "provision-" + strings.ReplaceAll(strings.ToLower(repo), "/", "-") + ".failed"
	}
	failed := filepath.Join(c.State, file)
	info, err := os.Stat(failed)
	allow := !c.Installed || err != nil || time.Since(info.ModTime()) >= time.Hour
	if check := s.check(c, allow); check != nil {
		if !allow {
			return check
		}
		event := map[string]any{"kind": "provision", "status": "fail", "error": check.Error()}
		return errors.Join(check, progress.Append(c, event), config.WriteFile(failed, nil))
	}
	if err == nil && info.Mode().IsRegular() && !config.Redirected(failed) {
		return os.Remove(failed)
	}
	return nil
}

func ForJob(c config.Config, script string) error {
	if !trusted() || !runner.ActiveJob(c, script) {
		return errDenied
	}
	return prepare(c, "")
}
func Run(c config.Config, args []string) error {
	if len(args) == 3 && args[1] == "--repo" {
		var err error
		c, err = scopedCLI(c, args[2])
		if err != nil {
			return err
		}
		args = args[:1]
	}
	if len(args) != 1 {
		return errors.New("expected --check or --install, optionally followed by --repo owner/name")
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
		return prepare(c, "")
	default:
		return errors.New("expected --check or --install")
	}
}
