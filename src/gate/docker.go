package gate

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"runtime"
	"slices"
	"strings"

	"software-factory/analysis"
	"software-factory/config"
	"software-factory/runner/host"
	"software-factory/version"
)

// The container only emits partial scanner and test evidence. The host checks
// native build reports and Sonar separately, and alone can issue a receipt.
const runnerOnly = "runner"
const runnerImage = "software-factory-ci:local"

type runnerEvidence struct {
	Source  string
	Policy  string
	Results report
}

func useDocker(c config.Config, tools []string, only string) bool {
	return runtime.GOOS == "windows" && only == "" && len(tools) > 0 && obj(c.Raw["quality"])["sonar_url"] == ""
}

func policyHash(c config.Config) string {
	raw, _ := json.Marshal(c.Raw["quality"])
	return fmt.Sprintf("%x", sha256.Sum256(raw))
}

func (r *report) writeRunnerEvidence(c config.Config, out io.Writer) error {
	return json.NewEncoder(out).Encode(runnerEvidence{version.Source, policyHash(c), *r})
}

func dockerArgs(root, head string) ([]string, error) {
	if strings.ContainsAny(root, ",\"\r\n") {
		return nil, errors.New("invalid Docker snapshot path")
	}
	// Only the detached temporary clone is mounted. No environment passthrough,
	// writable bind, Docker socket, checkout credentials or untracked host files.
	const script = `git config --global --add safe.directory /input
git config --global --add safe.directory /input/.git
exec /opt/factory/bin/factory quality-gate --repo-path /input --head "$1" --only runner`
	return []string{"docker", "run", "--rm", "--pull=never", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user", "runner", "--mount", "type=bind,src=" + root + ",dst=/input,readonly", "--entrypoint", "/bin/sh", runnerImage, "-ec", script, "factory", head}, nil
}

func (r *report) runDocker(c config.Config, root string, tools []string) error {
	args, err := dockerArgs(root, r.Head)
	if err != nil {
		return err
	}
	cmd, err := host.Command(context.Background(), args...)
	if err != nil {
		return errors.New("local quality gate requires Docker")
	}
	cmd.Env = analysis.Env()
	data, err := cmd.Output()
	if err != nil {
		return fmt.Errorf("local quality runner failed, check Docker and %s: %w", runnerImage, err)
	}
	return r.acceptEvidence(c, tools, data)
}

func (r *report) acceptEvidence(c config.Config, tools []string, data []byte) error {
	var evidence runnerEvidence
	if json.Unmarshal(data, &evidence) != nil || version.Source == "" || evidence.Source != version.Source || evidence.Policy != policyHash(c) {
		return errors.New("unverified local quality runner, rebuild " + runnerImage + " from the installed version")
	}
	result := evidence.Results
	if !result.Partial || result.Head != r.Head || !slices.Equal(result.Languages, r.Languages) {
		return errors.New("local scanner evidence does not match this checkout")
	}
	if len(result.Blockers) == 0 {
		if err := result.complete(tools); err != nil {
			return err
		}
	}
	r.Tools, r.Findings, r.Exceptions = result.Tools, result.Findings, result.Exceptions
	r.Failures, r.Blockers, r.Issues = result.Failures, result.Blockers, result.Issues
	for _, lang := range []string{"go", "python"} {
		if value, ok := result.Coverage[lang]; ok {
			r.Coverage[lang] = value
		}
	}
	if len(r.Blockers) > 0 {
		return ErrBlocked
	}
	return nil
}

func (r *report) complete(tools []string) error {
	for _, name := range tools {
		if name != "sonar" && !slices.ContainsFunc(r.Tools, func(row object) bool { return row["tool"] == name }) {
			return errScan
		}
	}
	for _, lang := range []string{"go", "python"} {
		if slices.Contains(r.Languages, lang) && r.Coverage[lang] == nil {
			return errors.New("missing runner coverage")
		}
	}
	return nil
}
