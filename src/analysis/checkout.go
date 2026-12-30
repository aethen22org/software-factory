// Package analysis builds coverage evidence and checks overall Sonar measurements.
package analysis

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"

	"software-factory/config"
	"software-factory/spawn"
)

var headSHA = regexp.MustCompile("^[0-9a-f]{40}$")

// Env restricts builds, tests and external scanners to toolchain settings.
// The Sonar scanner alone gets a token, on a fresh checkout after tests finish.
func Env() []string {
	env := []string{"GIT_TERMINAL_PROMPT=0", "GOTOOLCHAIN=local", "PYTHONUTF8=1", "PIP_NO_INPUT=1", "SEMGREP_SEND_METRICS=off"}
	for _, name := range strings.Fields("PATH PATHEXT SYSTEMROOT COMSPEC HOME USERPROFILE TMP TEMP TMPDIR LOCALAPPDATA APPDATA LANG GOPATH GOCACHE GOMODCACHE GOPROXY JAVA_HOME VIRTUAL_ENV SSL_CERT_FILE REQUESTS_CA_BUNDLE FACTORY_SEMGREP_RULES TFLINT_PLUGIN_DIR TRIVY_CACHE_DIR GOVULNDB") {
		if value := os.Getenv(name); value != "" {
			env = append(env, name+"="+value)
		}
	}
	if os.Getenv("GIT_ALLOW_PROTOCOL") == "file" {
		env = append(env, "GIT_ALLOW_PROTOCOL=file")
	}
	return env
}

func execute(root string, cmd *exec.Cmd, args ...string) (string, error) {
	cmd.Dir = root
	if cmd.Env == nil {
		cmd.Env = Env()
	}
	cmd.Args = append(cmd.Args, args...)
	data, err := cmd.Output()
	if err != nil {
		return "", fmt.Errorf("%s failed: %w", filepath.Base(cmd.Path), err)
	}
	return strings.TrimRight(string(data), "\r\n"), nil
}

func Git(root string, args ...string) (string, error) {
	return execute(root, spawn.NoConsole(exec.Command("git")), args...)
}

func checkHead(root, head string) error {
	actual, err := Git(root, "rev-parse", "HEAD")
	if err != nil || !headSHA.MatchString(head) || actual != head {
		return errors.New("requested head is not the checkout tip")
	}
	return nil
}

func Checkout(root, head string) error {
	if err := checkHead(root, head); err != nil {
		return err
	}
	state, err := Git(root, "status", "--porcelain", "--untracked-files=no")
	if err != nil || state != "" {
		return errors.New("tracked files changed during the build")
	}
	return nil
}

func tracked(root string) ([]string, error) {
	text, err := Git(root, "ls-files", "-z")
	if err != nil {
		return nil, err
	}
	if text == "" {
		return nil, nil
	}
	files := strings.Split(strings.TrimSuffix(text, "\x00"), "\x00")
	for _, file := range files {
		if !regular(root, file) {
			return nil, errors.New("unsupported link or unmaterialized tracked file")
		}
	}
	return files, nil
}

func Snapshot(repo, head, root string) ([]string, error) {
	if err := checkHead(repo, head); err != nil {
		return nil, err
	}
	if _, err := Git(repo, "clone", "--quiet", "--no-checkout", "--no-hardlinks", "--", repo, root); err != nil {
		return nil, err
	}
	if _, err := Git(root, "checkout", "--quiet", "--detach", head); err != nil {
		return nil, err
	}
	return tracked(root)
}

func regular(root, relative string) bool {
	if !filepath.IsLocal(relative) || strings.ContainsAny(relative, ",\r\n") {
		return false
	}
	dir, err := os.OpenRoot(root)
	if err != nil {
		return false
	}
	defer dir.Close()
	info, err := dir.Lstat(relative)
	if err != nil || !info.Mode().IsRegular() {
		return false
	}
	for p := filepath.Join(root, relative); p != filepath.Clean(root); p = filepath.Dir(p) {
		if config.Redirected(p) || p == filepath.Dir(p) {
			return false
		}
	}
	return true
}

func readReport(root, relative string) ([]byte, error) {
	if !regular(root, relative) {
		return nil, errors.New("missing or unsafe coverage report")
	}
	dir, err := os.OpenRoot(root)
	if err != nil {
		return nil, err
	}
	defer dir.Close()
	info, err := dir.Stat(relative)
	if err != nil || info.Size() > 64<<20 {
		return nil, errors.New("coverage report too large")
	}
	return dir.ReadFile(relative)
}

func createReport(root, relative string, data []byte) error {
	if !filepath.IsLocal(relative) || strings.ContainsAny(relative, ",\r\n") {
		return errors.New("unsafe coverage path")
	}
	dir, err := os.OpenRoot(root)
	if err != nil {
		return err
	}
	defer dir.Close()
	if err = dir.MkdirAll(filepath.Dir(relative), 0700); err != nil {
		return err
	}
	f, err := dir.OpenFile(relative, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	_, err = f.Write(data)
	return errors.Join(err, f.Close())
}
