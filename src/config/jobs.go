package config

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
)

const (
	TickName  = "software-factory-tick"
	DailyName = "software-factory-daily-review"
)

// CronJob keeps the scheduler's own IDs. Prompts and credentials stay in Hermes.
type CronJob struct {
	ID, Name, State, Script string
	Monitor                 string `json:"monitor_script"`
	NoAgent                 bool   `json:"no_agent"`
	Enabled                 bool
	PausedAt                string `json:"paused_at"`
}

func (j CronJob) Active() bool {
	return j.Enabled && j.State != "paused" && j.PausedAt == ""
}

func (j CronJob) ScriptTick() bool {
	return j.Name == TickName && j.NoAgent && j.Script == "factory-scan.sh" && j.Monitor == ""
}

func FactoryJobs(home string) (map[string]CronJob, error) {
	dir := filepath.Join(home, "cron")
	path := filepath.Join(dir, "jobs.json")
	if home == "" || Redirected(home) || Redirected(dir) || Redirected(path) {
		return nil, errors.New("invalid Hermes profile")
	}
	data, err := os.ReadFile(filepath.Clean(path))
	if err != nil {
		return nil, err
	}
	var store struct{ Jobs []CronJob }
	if err = json.Unmarshal(data, &store); err != nil {
		return nil, err
	}
	jobs := map[string]CronJob{}
	for _, j := range store.Jobs {
		if j.Name != TickName && j.Name != DailyName {
			continue
		}
		if _, ok := jobs[j.Name]; ok {
			return nil, errors.New("ambiguous factory job")
		}
		jobs[j.Name] = j
	}
	return jobs, nil
}
