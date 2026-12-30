// Package runner runs a single disposable, verified Docker runner at a time.
package runner

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"regexp"
	"strings"
	"time"

	"software-factory/config"
	"software-factory/runner/host"
	"software-factory/workflow"
)

type options struct{ mode, lane, repo string }
type command func(context.Context, ...string) (*exec.Cmd, error)
type manager struct {
	options
	cfg     config.Config
	pin     string
	request func(method, path string, input, output any) error
	cmd     command
}

var repoName = regexp.MustCompile("^aethen22org/[a-z0-9][a-z0-9_.-]*$")
var httpStatus = regexp.MustCompile("HTTP [0-9]{3}")

func laneArg(mode string, args []string) (string, []string, error) {
	lane := ""
	if len(args) > 0 && !strings.HasPrefix(args[0], "-") {
		lane, args = args[0], args[1:]
	} else if mode == "--smoke" {
		lane = ciLane
	}
	if lane != ciLane && lane != sonarLane {
		return "", nil, errors.New("expected factory-ci or factory-sonar")
	}
	return lane, args, nil
}

func parse(args []string) (options, error) {
	o := options{repo: repository}
	for len(args) > 0 {
		arg := args[0]
		args = args[1:]
		if arg == "--repo" && len(args) > 0 {
			o.repo = strings.ToLower(args[0])
			args = args[1:]
			continue
		}
		if o.mode != "" {
			return o, errors.New("expected a single runner mode")
		}
		switch arg {
		case "--check", "--factory", "--watch":
		case "--once", "--smoke":
			var err error
			o.lane, args, err = laneArg(arg, args)
			if err != nil {
				return o, err
			}
		default:
			return o, errors.New("unexpected runner option")
		}
		o.mode = strings.TrimPrefix(arg, "--")
	}
	if o.mode == "" || !repoName.MatchString(o.repo) || (o.mode == "factory" && o.repo != repository) {
		return o, errors.New("invalid runner mode or repository")
	}
	return o, nil
}

func Run(cfg config.Config, args []string) error {
	o, err := parse(args)
	if err != nil {
		return err
	}
	if os.Getenv("GITHUB_ACTIONS") != "" || os.Getenv("FACTORY_STAGE_WORKER") != "" {
		return errors.New("run on the trusted operator host only")
	}
	pin, err := workflow.Pin(cfg, o.repo)
	if err != nil {
		return err
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
	defer stop()
	m := manager{options: o, cfg: cfg, pin: pin, cmd: host.Command}
	m.request = func(method, path string, in, out any) error { return m.github(ctx, method, path, in, out) }
	return m.start(ctx)
}

func (m manager) start(ctx context.Context) error {
	if m.mode == "check" {
		return m.ready(ctx)
	}
	var wait time.Duration
	if m.mode == "factory" {
		wait = 2 * time.Second
	}
	return config.WithLock(lockPath(m.cfg), wait, func() error {
		if !m.active() {
			return nil
		}
		if err := m.ready(ctx); err != nil {
			if m.mode == "factory" && errors.Is(err, errHosted) {
				return nil
			}
			return err
		}
		if m.mode == "smoke" {
			return m.launch(ctx, m.lane)
		}
		return m.serve(ctx)
	})
}

func (m manager) active() bool { return m.mode != "factory" || leaseValid(m.cfg) }

func (m manager) github(ctx context.Context, method, path string, input, output any) error {
	if method == "DELETE" {
		ctx = context.WithoutCancel(ctx)
	}
	args := []string{"gh", "api", "--method", method, "repos/" + m.repo + path}
	if input != nil {
		args = append(args, "--input", "-")
	}
	cmd, err := m.cmd(ctx, args...)
	if err != nil {
		return err
	}
	if input != nil {
		data, err := json.Marshal(input)
		if err != nil {
			return err
		}
		cmd.Stdin = bytes.NewReader(data)
	}
	data, err := cmd.Output()
	if err != nil {
		// Never echo raw stderr or a response, which may contain a JIT credential.
		var exit *exec.ExitError
		status := "gh failed"
		if errors.As(err, &exit) {
			if code := httpStatus.Find(exit.Stderr); code != nil {
				status = string(code)
			}
		}
		if method == "DELETE" && status == "HTTP 404" {
			return nil
		}
		return fmt.Errorf("GitHub %s %s failed (%s)", method, path, status)
	}
	if output != nil && json.Unmarshal(data, output) != nil {
		return errors.New("invalid GitHub response")
	}
	return nil
}

func (m manager) get(path string, output any) error { return m.request("GET", path, nil, output) }

func (m manager) docker(ctx context.Context, args ...string) (string, error) {
	cmd, err := m.cmd(ctx, append([]string{"docker"}, args...)...)
	if err != nil {
		return "", err
	}
	out, err := cmd.Output()
	if err != nil {
		return "", fmt.Errorf("docker %s: %w", args[0], err)
	}
	return strings.TrimSpace(string(out)), nil
}

func (m manager) compose() []string {
	return []string{"compose", "-f", composeFile(m.cfg, m.mode == "factory")}
}

var errHosted = errors.New("public repository uses GitHub-hosted CI")

func (m manager) requirePrivate() error {
	var info struct {
		Name        string `json:"full_name"`
		Private     *bool
		Permissions struct{ Admin bool }
	}
	if err := m.get("", &info); err != nil {
		return err
	}
	if !strings.EqualFold(info.Name, m.repo) || info.Private == nil || !info.Permissions.Admin {
		return errors.New("cannot verify repository visibility and admin access")
	}
	if !*info.Private {
		return errHosted
	}
	return nil
}

func (m manager) ready(ctx context.Context) error {
	err := m.requirePrivate()
	if err != nil && (m.mode != "check" || !errors.Is(err, errHosted)) {
		return err
	}
	var permissions struct{ Enabled bool }
	if err := m.get("/actions/permissions", &permissions); err != nil {
		return err
	}
	if !permissions.Enabled {
		return errors.New("expected Actions enabled")
	}
	if errors.Is(err, errHosted) {
		fmt.Println("GitHub-hosted CI:", m.repo, "local runner disabled")
		return nil
	}
	if err := m.get("/actions/runners?per_page=1", &struct{}{}); err != nil {
		return err
	}
	if _, err := m.docker(ctx, append(m.compose(), "config", "--quiet")...); err != nil {
		return err
	}
	for _, args := range [][]string{{"info", "--format", "{{.OSType}}"}, {"image", "inspect", "software-factory-ci:local", "--format", "{{.Os}}"}} {
		value, err := m.docker(ctx, args...)
		if err != nil {
			return err
		}
		if value != "linux" {
			return errors.New("expected Linux Docker engine and runner image")
		}
	}
	fmt.Println("Ready:", m.repo, "Linux Docker, local runner image and Compose")
	return nil
}

func (m manager) serve(ctx context.Context) error {
	for m.active() {
		if err := m.requirePrivate(); err != nil {
			return err
		}
		lane, err := m.queuedLane(m.lane)
		if err != nil || !m.active() {
			return err
		}
		delay := 30 * time.Second
		if lane != "" {
			if err = m.launch(ctx, lane); err != nil {
				return err
			}
			if m.mode == "once" {
				return nil
			}
			delay = 2 * time.Second
		} else if m.mode == "once" {
			return fmt.Errorf("no verified %s job queued", m.lane)
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(delay):
		}
	}
	return nil
}
