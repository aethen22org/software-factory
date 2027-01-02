package provision

import (
	"fmt"
	"go/version"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"

	"software-factory/config"
	"software-factory/spawn"
)

// WinGet portable installs may have no Links entry. Use only these specific
// directories, never a package glob or the entire per-user PATH.
var userTools = map[string]string{
	"terraform": "Hashicorp.Terraform",
	"sops":      "SecretsOPerationS.SOPS",
	"age":       "FiloSottile.age",
	"aws":       "Amazon.AWSCLI",
}

func userTool(base, name string) string {
	id := userTools[name]
	if id == "" || !filepath.IsAbs(base) || strings.ContainsRune(base, os.PathListSeparator) {
		return ""
	}
	dir := filepath.Join(base, "Microsoft", "WinGet", "Packages", id+"_Microsoft.Winget.Source_8wekyb3d8bbwe")
	switch name {
	case "age":
		dir = filepath.Join(dir, "age")
	case "aws":
		dir = filepath.Join(base, "Programs", "Amazon", "AWSCLIV2")
	}
	path := filepath.Join(dir, name+".exe")
	if info, err := fs.Stat(os.DirFS(dir), filepath.Base(path)); err != nil || !info.Mode().IsRegular() || config.Redirected(path) || config.Redirected(dir) {
		return ""
	}
	return path
}

// GoSDK resolves the same verified compiler used by the installed workers.
func GoSDK(root string) string { return goSDK(root, executable("go")) }

// WorkerPath makes fresh installs visible to descendants of a long-running
// scheduler, even if a stale machine-wide tool is first on its inherited PATH.
func WorkerPath(root string) string {
	path := workerPath(runtime.GOOS, os.Getenv("LOCALAPPDATA"), os.Getenv("PATH"))
	if sdk := GoSDK(root); sdk != "" {
		path = filepath.Dir(sdk) + string(os.PathListSeparator) + path
	}
	return path
}

func workerPath(platform, base, path string) string {
	if platform == "windows" {
		for _, name := range []string{"curl", "terraform", "sops", "age", "aws", "bash", "node", "jq"} {
			if file := windowsTool(base, name); file != "" {
				path = filepath.Dir(file) + string(os.PathListSeparator) + path
			}
		}
	}
	return path
}

var toolVersion = regexp.MustCompile(`^(?:Terraform |sops |aws-cli/|GNU bash, version |curl |jq-)?v?([0-9]+\.[0-9]+\.[0-9]+)(?:\s|\(|$)`)

func versioned(name string) bool {
	return userTools[name] != "" || name == "node" || name == "bash" || name == "curl" || name == "jq"
}

func windowsTool(base, name string) string {
	switch name {
	case "curl":
		// Hermes Git Bash prepends a debug curl that warns before its version.
		// Windows hard-links its own curl to the component store.
		dir := filepath.Join(os.Getenv("SystemRoot"), "System32")
		if !filepath.IsAbs(dir) || strings.ContainsRune(dir, os.PathListSeparator) || config.Redirected(dir) {
			return ""
		}
		if info, err := fs.Lstat(os.DirFS(dir), "curl.exe"); err == nil && info.Mode().IsRegular() {
			return filepath.Join(dir, "curl.exe")
		}
		return ""
	case "bash":
		if file := knownFile(os.Getenv("ProgramFiles"), "Git", "bin", "bash.exe"); file != "" {
			return file
		}
		return knownFile(base, "Programs", "Git", "bin", "bash.exe")
	case "node":
		if knownFile(base, "Programs", "nodejs", "npm.cmd") != "" {
			return knownFile(base, "Programs", "nodejs", "node.exe")
		}
		return knownFile(os.Getenv("ProgramFiles"), "nodejs", "node.exe")
	case "jq":
		return knownFile(base, "Microsoft", "WinGet", "Packages", "jqlang.jq_Microsoft.Winget.Source_8wekyb3d8bbwe", "jq.exe")
	}
	return userTool(base, name)
}

func knownFile(base string, parts ...string) string {
	if !filepath.IsAbs(base) || strings.ContainsRune(base, os.PathListSeparator) {
		return ""
	}
	file := filepath.Join(base, filepath.Join(parts...))
	if info, err := fs.Stat(os.DirFS(filepath.Dir(file)), filepath.Base(file)); err == nil && info.Mode().IsRegular() && !config.Redirected(filepath.Dir(file)) && !config.Redirected(file) {
		return file
	}
	return ""
}

func toolPath(name string) string {
	if runtime.GOOS == "windows" {
		if file := windowsTool(os.Getenv("LOCALAPPDATA"), name); file != "" {
			return file
		}
		if name == "bash" {
			return "" // System32 bash.exe starts WSL.
		}
	}
	return executable(name)
}

func detected(path, name string) string {
	// Resolve a fixed command independently of the caller's candidate path.
	var cmd exec.Cmd
	switch name {
	case "terraform":
		cmd.Path = toolPath("terraform")
	case "sops":
		cmd.Path = toolPath("sops")
	case "age":
		cmd.Path = toolPath("age")
	case "aws":
		cmd.Path = toolPath("aws")
	case "node":
		cmd.Path = toolPath("node")
	case "bash":
		cmd.Path = toolPath("bash")
	case "curl":
		cmd.Path = toolPath("curl")
	case "jq":
		cmd.Path = toolPath("jq")
	default:
		return ""
	}
	if cmd.Path == "" || cmd.Path != path {
		return ""
	}
	cmd.Args = []string{name, "--version"}
	if name == "sops" {
		cmd.Args = append(cmd.Args, "--disable-version-check")
	}
	cmd.Env = append(packageEnv(), "CHECKPOINT_DISABLE=1", "SOPS_DISABLE_VERSION_CHECK=true", "LC_ALL=C")
	out, err := spawn.NoConsole(&cmd).CombinedOutput()
	match := toolVersion.FindSubmatch(out)
	if err != nil || match == nil {
		return ""
	}
	return string(match[1])
}

func (s system) inspect(name, minimum string) (string, error) {
	path := s.find(name)
	if path == "" {
		return "", fmt.Errorf("missing or incompatible %s", name)
	}
	if minimum == "" {
		return path, nil
	}
	found := detected(path, name)
	if found == "" {
		return path, fmt.Errorf("cannot verify %s version (requires %s)", name, minimum)
	}
	if version.Compare("go"+found, "go"+minimum) < 0 {
		return path, fmt.Errorf("outdated %s %s (requires %s)", name, found, minimum)
	}
	return path, nil
}
