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
	"software-factory/install"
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
		var err error
		switch args[0] {
		case "sync-runtime":
			err = install.Audit(cfg, &out)
		case "cleanup":
			err = cleanup.Execute(cfg, args[2], &out)
		default:
			return nil, errors.New("unknown review step")
		}
		return out.Bytes(), err
	}
}

func readJSON(gh command, target any, args ...string) bool {
	data, err := gh(args...)
	return err == nil && json.Unmarshal(data, target) == nil
}

type daily struct {
	Hours      int                     `json:"window_hours"`
	Ticks      int                     `json:"ticks"`
	TickErrors int                     `json:"tick_errors"`
	Stages     int                     `json:"stages"`
	Health     map[string]*stageHealth `json:"health"`
	Stalled    []string                `json:"stalled"`
	Stalls     []stall                 `json:"stall_evidence"`
	Errors     []failure               `json:"top_errors"`
	CI         ciReport                `json:"main_ci"`
	Drift      driftReport             `json:"drift"`
	Labels     labelReport             `json:"label_bootstrap"`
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
	recent := recentEvents(events, now.Add(-time.Duration(*hours)*time.Hour))
	report := daily{Hours: *hours, Health: map[string]*stageHealth{}, Stalled: []string{}, Stalls: []stall{}, Errors: []failure{}}
	report.summarize(cfg, w, events, recent)
	report.CI = mainCI(cfg, gh, now)
	ciJSON, err := json.Marshal(report.CI)
	if err != nil {
		return err
	}
	fmt.Fprintln(w, "main_ci", string(ciJSON))
	report.Drift = drift(cfg, self, recent, w)
	report.Labels = labels(cfg, gh, w)

	// Never remove the evidence if publishing the report fails. Explicit
	// previews are read-only even when the previous report is missing.
	if *requested != "dry" {
		file := filepath.Join(filepath.Dir(cfg.Progress), "daily-report.json")
		if err = config.WriteJSON(file, report); err != nil {
			return err
		}
	}
	if mode == "off" {
		fmt.Fprintln(w, "cleanup off")
		return nil
	}
	output, err := self("cleanup", "--mode", mode)
	if err != nil {
		return fmt.Errorf("cleanup failed: %w", err)
	}
	_, err = w.Write(output)
	return err
}

// Run executes a review. The daily cron entry point selects FACTORY_DAILY.
func Run(cfg config.Config, args []string) error {
	return run(cfg, args, os.Stdout, github, local(cfg), time.Now())
}
