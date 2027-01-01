package runner

import (
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"os"
	"strings"
	"time"
)

type registration struct {
	Runner struct{ ID int64 }
	Config string `json:"encoded_jit_config"`
}

func (m manager) launch(ctx context.Context, lane string) (err error) {
	project := "factory-" + strings.ToLower(rand.Text())
	compose := append(m.compose(), "-p", project)
	var jit registration
	defer func() {
		_, downErr := m.docker(context.WithoutCancel(ctx), append(compose, "down", "--volumes")...)
		err = errors.Join(err, downErr)
		if jit.Runner.ID > 0 {
			err = errors.Join(err, m.request("DELETE", runnerPath(jit.Runner.ID), nil, nil))
		}
	}()
	fmt.Printf("Starting %s (%s)\n", lane, project)
	if _, err = m.docker(ctx, append(compose, "up", "-d", "--wait", "--wait-timeout", "240", lane)...); err != nil {
		return err
	}
	// Queue contents may change during an image pull or Sonar startup.
	current, err := m.queuedLane(lane)
	if err != nil || !m.active() || (current == "" && m.mode != "smoke") {
		return err
	}
	label := lane
	if m.mode == "smoke" {
		label = project
	}
	body := map[string]any{"name": project, "runner_group_id": 1, "labels": []string{"self-hosted", "linux", "x64", label}, "work_folder": "_work"}
	// Visibility may have changed while Docker was starting.
	if err = m.requirePrivate(); err != nil {
		return err
	}
	if err = m.request("POST", "/actions/runners/generate-jitconfig", body, &jit); err != nil {
		return err
	}
	if jit.Runner.ID <= 0 || jit.Config == "" || strings.ContainsAny(jit.Config, "\r\n") {
		return errors.New("invalid JIT registration")
	}
	if !m.active() {
		return nil
	}
	return m.listen(ctx, compose, lane, jit)
}

func runnerPath(id int64) string { return fmt.Sprintf("/actions/runners/%d", id) }

func listenerScript(lane string) string {
	// The listener consumes and clears this variable before launching the job.
	script := "unset ACTIONS_RUNNER_PRINT_LOG_TO_STDOUT; read -r ACTIONS_RUNNER_INPUT_JITCONFIG; export ACTIONS_RUNNER_INPUT_JITCONFIG; "
	if lane == sonarLane {
		// Only for the disposable private server on the runner's loopback interface.
		script += "export SONAR_BOOTSTRAP_PASSWORD=admin; "
	}
	return script + "exec ./bin/Runner.Listener run"
}

func (m manager) listen(ctx context.Context, compose []string, lane string, jit registration) error {
	args := append([]string{"docker"}, compose...)
	cmd, err := m.cmd(ctx, append(args, "exec", "-T", lane, "bash", "-ec", listenerScript(lane))...)
	if err != nil {
		return err
	}
	cmd.Stdin = strings.NewReader(jit.Config + "\n")
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	if err = cmd.Start(); err != nil {
		return err
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait(); close(done) }()
	ticker := time.NewTicker(30 * time.Second)
	if m.mode == "smoke" {
		ticker.Reset(2 * time.Second)
	}
	defer ticker.Stop()
	m.lane = lane
	err = m.wait(jit.Runner.ID, done, ticker.C)
	// A smoke check or expired idle listener stops before the process exits.
	_ = cmd.Process.Kill()
	<-done
	return err
}

// Only a smoke registration has a readiness deadline. For real jobs, retain
// the listener until completion or confirmed idle after a pause or cancellation.
func (m manager) wait(id int64, done <-chan error, ticks <-chan time.Time) error {
	for attempts := 1; ; attempts++ {
		select {
		case err := <-done:
			if m.mode == "smoke" {
				return errors.New("smoke runner exited before becoming ready")
			}
			return err
		case <-ticks:
			if stop, err := m.retire(id, attempts); stop {
				return err
			}
		}
	}
}

func (m manager) retire(id int64, attempts int) (bool, error) {
	if m.mode != "smoke" {
		return m.idle(id), nil
	}
	var state struct {
		Status string
	}
	err := m.get(runnerPath(id), &state)
	if err != nil {
		return true, err
	}
	if state.Status == "online" {
		fmt.Println("GitHub confirmed disposable runner online")
		return true, nil
	}
	if attempts >= 30 {
		return true, errors.New("smoke runner did not come online")
	}
	return false, nil
}

func (m manager) idle(id int64) bool {
	confirmed := func() bool {
		var state struct{ Busy *bool }
		return m.get(runnerPath(id), &state) == nil && state.Busy != nil && !*state.Busy
	}
	if !confirmed() {
		return false
	}
	if !m.active() {
		return true
	}
	// A run may have been canceled during registration. Recheck the runner
	// after reading the queue in case it picked up work in the meantime.
	lane, err := m.queuedLane(m.lane)
	return err == nil && lane == "" && confirmed()
}
