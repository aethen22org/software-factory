// Package gate runs independent scanners against an immutable source snapshot.
package gate

import (
	"bytes"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"regexp"
	"slices"
	"strings"

	"software-factory/analysis"
	"software-factory/config"
	"software-factory/policy"
	"software-factory/spawn"
)

const configFlag = "--config"
const osvTool = "osv-scanner"
const lintTool = "golangci-lint"
const auditTool = "pip-audit"

type command struct {
	name, dir, manifest string
	args                []string
}

var errScan = errors.New("incomplete scanner evidence")
var skip = regexp.MustCompile(`(?i)(?:#|//|/\*|<!--)\s*(?:trivy:ignore|tfsec:ignore|checkov:skip|bridgecrew:skip|tflint-ignore|nolint\b|#nosec\b)`)
var dbError = regexp.MustCompile(`(?i)unreachable|connection (?:refused|reset)|timed? out|timeout|failed to (?:download|fetch|load|update|query)|could not (?:fetch|resolve)|database (?:unavailable|error)|network error|error querying|no such host|unrecognized vulndb format`)
var blockedFiles = strings.Fields(".semgrepignore osv-scanner.toml .trivyignore .checkov.baseline checkov.baseline semgrep_baseline.json .bandit .checkov.yml .checkov.yaml trivy.yaml trivy.yml .trivyignore.yaml .trivyignore.yml")
var plans = strings.Fields("plan.json tfplan.json terraform-plan.json")
var locks = map[string][]string{
	"python":     strings.Fields("pipfile.lock poetry.lock pdm.lock uv.lock pylock.toml"),
	"javascript": strings.Fields("package-lock.json yarn.lock pnpm-lock.yaml bun.lock"),
	"go":         {"go.mod"},
	"kotlin":     strings.Fields("gradle.lockfile buildscript-gradle.lockfile pom.xml verification-metadata.xml"),
}

func requirements(file string) bool {
	name := strings.ToLower(path.Base(file))
	return strings.HasPrefix(name, "requirements") && strings.HasSuffix(name, ".txt")
}
func manifest(file string) string {
	if requirements(file) {
		return "python"
	}
	for lang, list := range locks {
		if slices.Contains(list, strings.ToLower(path.Base(file))) {
			return lang
		}
	}
	return ""
}
func checkTree(tree fs.FS, files []string) error {
	for _, file := range files {
		name := strings.ToLower(file)
		if slices.Contains(blockedFiles, path.Base(name)) || slices.Contains(strings.Split(name, "/"), ".tflint.d") {
			return errors.New("untrusted scanner policy")
		}
		if slices.Contains([]string{"go", "terraform", "shell", "yaml", "dockerfile"}, policy.Language(file)) {
			b, err := fs.ReadFile(tree, file)
			if err != nil || skip.Match(b) {
				return errors.New("unreadable file or inline suppression")
			}
		}
	}
	return nil
}
func semgrepArgs(cfg config.Config, files []string) ([]string, error) {
	dir := os.Getenv("FACTORY_SEMGREP_RULES")
	if !filepath.IsAbs(dir) {
		return nil, errors.New("missing pinned Semgrep rules")
	}
	q := cfg.Raw["quality"].(map[string]any)
	pins, _ := q["tool_versions"].(map[string]any)
	sha, err := analysis.Git(dir, "rev-parse", "HEAD")
	if err != nil || sha != pins["semgrep-rules"] {
		return nil, errors.New("wrong Semgrep rules revision")
	}
	status, err := analysis.Git(dir, "status", "--porcelain")
	if err != nil || status != "" {
		return nil, errors.New("modified Semgrep rules")
	}
	return semgrepFlags(cfg, dir, files)
}
func semgrepFlags(cfg config.Config, dir string, files []string) ([]string, error) {
	args := []string{"scan", "--experimental"}
	for _, lang := range strings.Fields("python go javascript typescript kotlin bash dockerfile yaml") {
		before := len(args)
		err := fs.WalkDir(os.DirFS(dir), lang, func(file string, d fs.DirEntry, err error) error {
			if err == nil && d.IsDir() && d.Name() == "security" {
				args = append(args, configFlag, filepath.Join(dir, file))
			}
			return err
		})
		if err != nil || len(args) == before {
			return nil, errors.New("incomplete Semgrep rules")
		}
	}
	args = append(args, "--metrics=off", "--json", configFlag, filepath.Join(cfg.Scripts, "quality.semgrep.yaml"), "--no-rewrite-rule-ids", "--disable-nosem", "--no-git-ignore", "--strict", "--timeout=30", "--", ".")
	for _, file := range files {
		parts := strings.Split(file, "/")
		if (slices.Contains(parts, "tests") || slices.Contains(parts, "test")) && slices.Contains([]string{"go", "yaml", "shell", "dockerfile"}, policy.Language(file)) {
			args = append(args, file)
		}
	}
	return args, nil
}
func trivyCommands(cfg config.Config, files []string) []command {
	ignore := filepath.Join(cfg.Scripts, "quality.trivyignore")
	base := []string{"config", "--format", "json", "--include-non-failures", "--ignorefile", ignore}
	args := slices.Clone(base)
	if slices.Contains(policy.Languages(files), "dockerfile") {
		args = append(args, "--file-patterns", "dockerfile:(?i)(^|/)dockerfile$")
	}
	var list []command
	for _, f := range files {
		if slices.Contains(plans, strings.ToLower(path.Base(f))) {
			args = append(args, "--skip-files", f)
			list = append(list, command{"trivy", "", f, append(slices.Clone(base), f)})
		}
	}
	if slices.Contains(policy.Languages(files), "yaml") {
		args = append(args, "--misconfig-scanners", "azure-arm,cloudformation,dockerfile,helm,kubernetes,terraform,terraformplan-json,terraformplan-snapshot,ansible,yaml", "--config-check", filepath.Join(cfg.Scripts, "quality.trivy.rego"), "--check-namespaces", "factory")
	}
	return append(list, command{"trivy", "", "", append(args, ".")}, command{"trivy", "", "", []string{"fs", "--scanners", "vuln", "--db-repository", "ghcr.io/aquasecurity/trivy-db:2", "--format", "json", "--no-progress", "--show-suppressed", "--ignorefile", ignore, "."}})
}

func commands(cfg config.Config, tool, root string, files []string) ([]command, error) {
	switch tool {
	case "semgrep":
		a, err := semgrepArgs(cfg, files)
		return []command{{"osemgrep", "", "", a}}, err
	case "bandit":
		dir := analysis.PythonScope(root, files)
		return []command{{tool, "", "", []string{"-q", "--ignore-nosec", "-r", "-f", "json", dir}}}, nil
	case "trivy":
		return trivyCommands(cfg, files), nil
	case "tflint":
		dir := filepath.Join(cfg.Scripts, "policies")
		entries, err := os.ReadDir(dir)
		if err != nil || len(entries) != 1 || entries[0].Name() != "quality.rego" || config.Redirected(dir) || config.Redirected(filepath.Join(dir, "quality.rego")) {
			return nil, errors.New("unexpected OPA policies")
		}
	}
	return moduleCommands(cfg, tool, root, files)
}
func moduleCommands(cfg config.Config, tool, root string, files []string) ([]command, error) {
	var list []command
	dirs := map[string]bool{}
	for _, f := range files {
		dir := path.Dir(f)
		switch tool {
		case "tflint":
			if strings.HasSuffix(f, ".tf") && !dirs[dir] {
				dirs[dir] = true
				list = append(list, command{tool, dir, "", []string{"--format=json", configFlag, filepath.Join(cfg.Scripts, "quality.tflint.hcl")}})
			}
		case "golangci", "govulncheck":
			if path.Base(f) == "go.mod" {
				list = append(list, goCmd(cfg, tool, dir, f))
			}
		case "osv", auditTool:
			if item := dependency(cfg, tool, root, f); item.name != "" {
				list = append(list, item)
			}
		}
	}
	if len(list) == 0 {
		return nil, errors.New("no scanner target")
	}
	return list, nil
}
func goCmd(cfg config.Config, tool, dir, file string) command {
	if tool == "govulncheck" {
		return command{tool, dir, file, []string{"-json", "-scan=module"}}
	}
	return command{lintTool, dir, file, []string{"run", configFlag, filepath.Join(cfg.Scripts, "quality.golangci.yml"), "--show-stats=false", "--output.json.path=stdout", "--output.text.path=" + os.DevNull, "./..."}}
}
func dependency(cfg config.Config, tool, root, file string) command {
	if tool == "osv" && manifest(file) != "" {
		args := []string{"scan", "source", "--format=json", "--no-ignore", "--all-vulns"}
		if requirements(file) {
			args = append(args, "--all-packages")
		}
		return command{osvTool, "", file, append(args, "--config="+filepath.Join(cfg.Scripts, "quality.osv.toml"), "-L", file)}
	}
	if tool == auditTool {
		args := []string{"--strict", "-f", "json"}
		if requirements(file) {
			return command{tool, "", file, append(args, "-r", file)}
		}
		if path.Base(file) == "pyproject.toml" {
			data, err := fs.ReadFile(os.DirFS(root), file)
			if err != nil || bytes.Contains(data, []byte("[project]")) {
				return command{tool, "", file, append(args, "--", path.Dir(file))}
			}
		}
	}
	return command{}
}

func (c command) execute(cfg config.Config, root string) ([]byte, string, int, error) {
	cmd := scanner(c.name)
	if cmd == nil || cmd.Err != nil || !filepath.IsAbs(cmd.Path) {
		return nil, "", 0, fmt.Errorf("missing trusted %s", c.name)
	}
	cmd.Args = append(cmd.Args, c.args...)
	cmd.Dir, cmd.Env = filepath.Join(root, c.dir), analysis.Env()
	if c.name == "tflint" {
		cmd.Env = append(cmd.Env, "TFLINT_OPA_POLICY_DIR="+filepath.Join(cfg.Scripts, "policies"))
	}
	if c.name == auditTool {
		cmd.Env = append(cmd.Env, "PIP_IGNORE_INSTALLED=1")
	}
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	out, err := cmd.Output()
	code := cmd.ProcessState.ExitCode()
	if dbError.Match(stderr.Bytes()) {
		return nil, "", code, errors.New("scanner network or database unavailable")
	}
	allowed := map[string]int{"tflint": 2, "govulncheck": 3}
	if err != nil && code != max(1, allowed[c.name]) {
		return nil, "", code, fmt.Errorf("scanner exited %d", code)
	}
	return out, stderr.String(), code, nil
}

func scanner(name string) *exec.Cmd {
	switch name {
	case "tflint":
		return spawn.NoConsole(exec.Command("tflint"))
	case "trivy":
		return spawn.NoConsole(exec.Command("trivy"))
	case osvTool:
		return spawn.NoConsole(exec.Command("osv-scanner"))
	case auditTool:
		return spawn.NoConsole(exec.Command("pip-audit"))
	case "govulncheck":
		return spawn.NoConsole(exec.Command("govulncheck"))
	case lintTool:
		return spawn.NoConsole(exec.Command("golangci-lint"))
	case "bandit":
		return spawn.NoConsole(exec.Command("bandit"))
	case "osemgrep":
		return spawn.NoConsole(exec.Command("osemgrep"))
	}
	return nil
}
