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

// WorkerPath makes fresh installs visible to descendants of a long-running
// scheduler, even if a stale machine-wide tool is first on its inherited PATH.
func WorkerPath() string {
	return workerPath(runtime.GOOS, os.Getenv("LOCALAPPDATA"), os.Getenv("PATH"))
}

func workerPath(platform, base, path string) string {
	if platform == "windows" {
		for _, name := range []string{"terraform", "sops", "age", "aws"} {
			if file := userTool(base, name); file != "" {
				path = filepath.Dir(file) + string(os.PathListSeparator) + path
			}
		}
	}
	return path
}

var toolVersion = regexp.MustCompile(`^(?:Terraform |sops |aws-cli/)?v?([0-9]+\.[0-9]+\.[0-9]+)(?:\s|$)`)

func toolPath(name string) string {
	if runtime.GOOS == "windows" {
		if file := userTool(os.Getenv("LOCALAPPDATA"), name); file != "" {
			return file
		}
	}
	return executable(name)
}

func detected(path, name string) string {
	// Resolve a fixed command independently of the caller's candidate path.
	var cmd exec.Cmd
	switch name {
	case "terraform":
		cmd.Path, cmd.Args = toolPath("terraform"), []string{"terraform", "--version"}
	case "sops":
		cmd.Path, cmd.Args = toolPath("sops"), []string{"sops", "--version", "--disable-version-check"}
	case "age":
		cmd.Path, cmd.Args = toolPath("age"), []string{"age", "--version"}
	case "aws":
		cmd.Path, cmd.Args = toolPath("aws"), []string{"aws", "--version"}
	default:
		return ""
	}
	if cmd.Path == "" || cmd.Path != path {
		return ""
	}
	cmd.Env = append(packageEnv(), "CHECKPOINT_DISABLE=1", "SOPS_DISABLE_VERSION_CHECK=true")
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
