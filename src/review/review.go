// Package review builds the daily evidence report before optional cleanup.
package review

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"

	"software-factory/cleanup"
	"software-factory/config"
	"software-factory/cronhealth"
	"software-factory/install"
	"software-factory/progress"
	"software-factory/provision"
	"software-factory/runner/host"
)

type command func(...string) ([]byte, error)

func github(args ...string) ([]byte, error) {
	cmd, err := host.Command(context.Background(), append([]string{"gh"}, args...)...)
	if err != nil {
		return nil, err
	}
	return cmd.Output()
}

func local(cfg config.Config) command {
	return func(args ...string) ([]byte, error) {
		var out bytes.Buffer
		if args[0] != "sync-runtime" {
			return nil, errors.New("unknown review step")
		}
		err := install.Audit(cfg, &out)
		return out.Bytes(), err
	}
}

func readJSON(gh command, target any, args ...string) bool {
	data, err := gh(args...)
	return err == nil && json.Unmarshal(data, target) == nil
}

type daily struct {
	Hours      int                         `json:"window_hours"`
	Ticks      int                         `json:"ticks"`
	TickErrors int                         `json:"tick_errors"`
	Cron       cronhealth.Report           `json:"cron_health"`
	Host       hostReport                  `json:"host_tools"`
	Stages     int                         `json:"stages"`
	Health     map[string]*stageHealth     `json:"health"`
	Stalled    []string                    `json:"stalled"`
	Stalls     []stall                     `json:"stall_evidence"`
	Errors     []failure                   `json:"top_errors"`
	CI         ciReport                    `json:"main_ci"`
	Drift      driftReport                 `json:"drift"`
	Labels     labelReport                 `json:"label_bootstrap"`
	Work       map[string]cleanup.Evidence `json:"issue_work,omitempty"`
}

type hostReport struct {
	Status      string   `json:"status"`
	Issues      []string `json:"issues"`
	Failures    int      `json:"failures"`
	LastFailure string   `json:"last_failure,omitempty"`
}

func hostTools(cfg config.Config, recent []event) hostReport {
	r := hostReport{Status: "ok", Issues: []string{}}
	if err := provision.Run(cfg, []string{"--check"}); err != nil {
		r.Status = "blocked"
		r.Issues = strings.Split(err.Error(), "\n")
	}
	for _, e := range recent {
		if e.Kind == "provision" && e.Status == "fail" {
			r.Failures++
			r.LastFailure = progress.Sanitize(e.Error, 1000)
		}
	}
	return r
}

func cleanupMode(cfg config.Config, requested string) (string, error) {
	mode := requested
	if mode == "" {
		mode = strings.ToLower(strings.TrimSpace(text(cfg.Raw["cleanup_mode"])))
		if mode != "dry" && (mode != "apply" || os.Getenv("FACTORY_DAILY") != "1") {
			mode = "off"
		}
	}
	switch mode {
	case "dry", "off":
		return mode, nil
	case "apply":
		if !cleanup.Authorized(cfg) {
			return "", errors.New("cleanup blocked: daily/orchestrator authority required")
		}
		return mode, nil
	default:
		return "", errors.New("--cleanup must be dry, apply or off")
	}
}

func run(cfg config.Config, args []string, w io.Writer, gh, self command, now time.Time) error {
	fs := flag.NewFlagSet("daily-review", flag.ContinueOnError)
	hours := fs.Int("hours", 24, "elapsed hours to review")
	requested := fs.String("cleanup", "", "dry, off or apply")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if fs.NArg() != 0 || *hours < 0 || *hours > int((1<<63-1)/time.Hour) {
		return errors.New("expected a nonnegative review window")
	}
	mode, err := cleanupMode(cfg, *requested)
	if err != nil {
		return err
	}
	events, err := readEvents(cfg.Progress)
	if err != nil {
		return err
	}
	since := now.Add(-time.Duration(*hours) * time.Hour)
	recent := recentEvents(events, since)
	report := daily{Hours: *hours, Health: map[string]*stageHealth{}, Stalled: []string{}, Stalls: []stall{}, Errors: []failure{}}
	report.summarize(cfg, w, events, recent)
	report.Cron = cronhealth.Snapshot(cfg, since, now)
	cronJSON, err := json.Marshal(report.Cron)
	if err != nil {
		return err
	}
	fmt.Fprintln(w, "cron_health", string(cronJSON))
	report.Host = hostTools(cfg, recent)
	hostJSON, err := json.Marshal(report.Host)
	if err != nil {
		return err
	}
	fmt.Fprintln(w, "host_tools", string(hostJSON))
	report.CI = mainCI(cfg, gh, now)
	ciJSON, err := json.Marshal(report.CI)
	if err != nil {
		return err
	}
	fmt.Fprintln(w, "main_ci", string(ciJSON))
	report.Drift = drift(cfg, self, recent, w)
	report.Labels = labels(cfg, gh, w)

	file := filepath.Join(filepath.Dir(cfg.Progress), "daily-report.json")
	return cleanup.Review(cfg, mode, w, func(work map[string]cleanup.Evidence) error {
		report.Work = work
		if *requested == "dry" {
			return json.NewEncoder(w).Encode(work)
		}
		return config.WriteJSON(file, report)
	})
}

// Run executes a review. The daily cron entry point selects FACTORY_DAILY.
func Run(cfg config.Config, args []string) error {
	return run(cfg, args, os.Stdout, github, local(cfg), time.Now())
}
