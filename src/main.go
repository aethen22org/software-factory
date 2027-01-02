// Command factory is the single host and CI entry point.
package main

import (
	"errors"
	"fmt"
	"os"
	"slices"
	"strings"

	"software-factory/analysis"
	"software-factory/cleanup"
	"software-factory/config"
	"software-factory/cronhealth"
	"software-factory/gate"
	"software-factory/install"
	"software-factory/pilot"
	"software-factory/progress"
	"software-factory/provision"
	"software-factory/repair"
	"software-factory/review"
	"software-factory/runner"
	"software-factory/scan"
	"software-factory/strata"
	"software-factory/version"
	"software-factory/workflow"
)

const (
	dailyJob = "daily-review-job"
	scanJob  = "factory-scan"
)

type action func(config.Config, []string) error

var commands = map[string]action{
	"cleanup": cleanup.Run, "status": scan.Status,
	scanJob: scan.Run, "factory-log": progress.Run, "daily-review": review.Run, dailyJob: review.Run,
	"sync-runtime": install.Run, "tool-setup": provision.Run, "repair-pr": repair.Run,
	"quality-workflow": workflow.Run, "quality-build": analysis.Build, "quality-sonar": analysis.Sonar,
	"quality-gate": gate.Run, "runner-manager": runner.Run, "hermes-pilot": pilot.Run, "strata": strata.Run,
}

func cron(c config.Config, name string) error {
	if err := version.Check(c.Root); err != nil {
		return err
	}
	script := name + ".sh"
	if !runner.ActiveJob(c, script) {
		return errors.New("factory job is not enabled in the installed profile")
	}
	// A Docker outage must not prevent the monitor or daily report from running.
	if err := provision.ForJob(c, script); err != nil {
		fmt.Fprintln(os.Stderr, err)
	}
	if err := runner.Touch(c, script); err != nil {
		fmt.Fprintln(os.Stderr, err)
	}
	if err := install.ReconcileSkills(c); err != nil {
		return fmt.Errorf("managed skill check: %w", err)
	}
	if name == dailyJob {
		return os.Setenv("FACTORY_DAILY", "1")
	}
	if err := review.EnsureMainCI(c); err != nil {
		fmt.Fprintln(os.Stderr, "factory: daily CI recovery:", err)
	}
	// Telemetry is best effort. Never stop issue work on a history outage.
	if err := cronhealth.Capture(c); err != nil {
		fmt.Fprintln(os.Stderr, "factory: cron history unavailable")
	}
	return nil
}

func run(exe string, args []string) error {
	if len(args) == 0 || args[0] == "--help" {
		fmt.Println("factory version [--check] | status | factory-scan | factory-log | daily-review | cleanup | sync-runtime | tool-setup | runner-manager | quality-build | quality-gate | quality-sonar | quality-workflow | hermes-pilot | repair-pr | strata")
		return nil
	}
	name, args := args[0], args[1:]
	if name == "version" || name == "--version" {
		return showVersion(exe, args)
	}
	fn := commands[name]
	if fn == nil {
		return errors.New("unknown command, use factory --help")
	}
	if name == "quality-gate" {
		if err := gateConfig(args); err != nil {
			return err
		}
	}
	c, err := config.Load(exe)
	if err != nil {
		return err
	}
	tick := name == scanJob && c.Installed && (len(args) == 0 || slices.Equal(args, []string{"--monitor"}))
	if name == dailyJob || tick {
		return runJob(c, exe, name, args)
	}
	return fn(c, args)
}

func runJob(c config.Config, exe, name string, args []string) error {
	if name == scanJob && len(args) == 1 {
		// Resume before the version check in case a previous refresh stopped
		// after fast-forwarding main. Never extend the old runner's lease here.
		if handled, refreshErr := install.ResumeRefresh(c, exe); handled {
			return refreshErr
		}
	}
	if err := cron(c, name); err != nil {
		return err
	}
	return commands[name](c, args)
}

func gateConfig(args []string) error {
	for i, arg := range args {
		if path, ok := strings.CutPrefix(arg, "--config="); ok {
			return os.Setenv("FACTORY_CONFIG", path)
		}
		if arg == "--config" && i+1 < len(args) {
			return os.Setenv("FACTORY_CONFIG", args[i+1])
		}
	}
	return nil
}

func main() {
	exe, err := os.Executable()
	if err == nil {
		err = run(exe, os.Args[1:])
	}
	if err != nil {
		if errors.Is(err, install.ErrRefreshCopy) {
			os.Exit(75)
		}
		fmt.Fprintln(os.Stderr, "factory:", err)
		if errors.Is(err, gate.ErrBlocked) {
			os.Exit(2)
		}
		os.Exit(1)
	}
}

func showVersion(exe string, args []string) error {
	fmt.Println(version.Number())
	if len(args) == 0 {
		return nil
	}
	if len(args) != 1 || args[0] != "--check" {
		return errors.New("expected version [--check]")
	}
	c, err := config.Load(exe)
	if err != nil {
		return err
	}
	return version.Check(c.Root)
}
