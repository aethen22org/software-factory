package cronhealth

import (
	"path/filepath"
	"time"

	"software-factory/config"
)

type Report struct {
	Status  string     `json:"status"`
	Since   time.Time  `json:"since,omitzero"`
	Through time.Time  `json:"through,omitzero"`
	Tick    *jobHealth `json:"tick,omitempty"`
	Daily   *jobHealth `json:"daily_review,omitempty"`
}

type jobHealth struct {
	Enabled          bool               `json:"enabled"`
	Completed        int                `json:"completed"`
	Failed           int                `json:"failed"`
	Recovered        int                `json:"failures_followed_by_success"`
	Other            int                `json:"cancelled_or_unknown,omitempty"`
	CatchUps         int                `json:"missed_groups"`
	Suppressed       int                `json:"suppressed_deliveries"`
	DeliveryFailures int                `json:"delivery_failures"`
	Queued           int                `json:"delivery_pending,omitempty"`
	Unconfirmed      int                `json:"delivery_unknown,omitempty"`
	Open             int                `json:"open_incidents"`
	Resolved         int                `json:"resolved_incidents"`
	LastOK           time.Time          `json:"last_success,omitzero"`
	MeanMS           int64              `json:"mean_duration_ms"`
	MaxMS            int64              `json:"max_duration_ms"`
	MaxDelayMS       int64              `json:"max_start_delay_ms"`
	AgentRuns        int                `json:"agent_runs"`
	Idle             int                `json:"agent_reported_idle"`
	NoTools          int                `json:"agent_runs_without_tools"`
	Tools            int                `json:"tool_calls"`
	Commands         int                `json:"commands"`
	Repeats          int                `json:"repeat_commands"`
	CommandFailures  int                `json:"failed_commands"`
	Denied           int                `json:"denied_commands"`
	Missing          int                `json:"missing_activity,omitempty"`
	Causes           map[string]int     `json:"failure_causes,omitempty"`
	Examples         map[string]example `json:"latest_examples,omitempty"`
}

type example struct {
	At         time.Time `json:"finished_at"`
	DurationMS int64     `json:"duration_ms"`
	Activity   activity  `json:"activity"`
}

func (j *jobHealth) note(kind string, r run) {
	if r.Finished.After(j.Examples[kind].At) {
		j.Examples[kind] = example{r.Finished, r.DurationMS, r.Activity}
	}
}

func (j *jobHealth) record(r run) {
	switch r.Status {
	case completed:
		j.Completed++
		if r.Finished.After(j.LastOK) {
			j.LastOK = r.Finished
		}
	case failed:
		j.Failed++
		j.Causes[r.Cause]++
		j.note(r.Cause, r)
	case missed:
		// A catch-up record can span an intentional pause. Never count it as a failure.
		j.CatchUps++
		return
	default:
		j.Other++
	}
	if r.MissingActivity {
		j.Missing++
	}
	j.recordActivity(r)
}

func (j *jobHealth) delivery(r run) {
	switch r.Delivery {
	case suppressed, "suppressed_acked":
		j.Suppressed++
	case failed:
		j.DeliveryFailures++
		j.note("delivery", r)
	case "queued":
		j.Queued++
	case "unknown":
		j.Unconfirmed++
	}
}

func (j *jobHealth) recordActivity(r run) {
	a := r.Activity
	if a.Idle {
		j.Idle++
	}
	if a.Agent {
		j.AgentRuns++
		if a.Tools == 0 {
			j.NoTools++
		}
	}
	j.Tools += a.Tools
	j.Commands += a.Commands
	j.Repeats += a.Repeats
	j.CommandFailures += a.Failed
	j.Denied += a.Denied
	if a.Failed+a.Denied+a.Repeats > 0 {
		j.note("commands", r)
	}
}

func summarize(job config.CronJob, h history) *jobHealth {
	j := &jobHealth{Enabled: job.Active(), Causes: map[string]int{}, Examples: map[string]example{}}
	var measured int64
	for _, r := range h.Runs {
		if r.Job != job.ID {
			continue
		}
		j.delivery(r)
		if r.Finished.Before(h.Since) {
			continue
		}
		j.record(r)
		if !r.Started.IsZero() {
			j.MeanMS += r.DurationMS
			measured++
			j.MaxMS = max(j.MaxMS, r.DurationMS)
			j.MaxDelayMS = max(j.MaxDelayMS, r.DelayMS)
		}
	}
	if measured > 0 {
		j.MeanMS /= measured
	}
	for _, r := range h.Runs {
		if r.Job == job.ID && r.Status == failed && !r.Finished.Before(h.Since) && j.LastOK.After(r.Finished) {
			j.Recovered++
		}
	}
	return j
}

func (s source) incidents(job string, since time.Time, j *jobHealth) error {
	return s.executions.QueryRow(`SELECT count(*) FILTER(WHERE state NOT IN ('closed','resolved')),
 count(*) FILTER(WHERE state IN ('closed','resolved') AND julianday(closed_at)>=julianday(?))
 FROM cron_incidents WHERE job_id=?`, since.Format(time.RFC3339Nano), s.jobs[job].ID).Scan(&j.Open, &j.Resolved)
}

// Snapshot is read-only. Merge the final executions since the last monitor
// with its saved history, excluding this still-running daily execution.
func Snapshot(cfg config.Config, since, now time.Time) Report {
	missing := Report{Status: "unavailable"}
	if config.WorkerContext(cfg) {
		return missing
	}
	src, err := open(cfg.Home)
	if err != nil {
		return missing
	}
	defer src.close()
	path := cachePath(cfg)
	h, err := load(path, since)
	if err != nil || src.collect(&h, now) != nil {
		return missing
	}
	h.retire(filepath.Dir(path), src.jobs[config.DailyName].ID)
	report := Report{Status: "ok", Since: h.Since, Through: now.UTC(),
		Tick: summarize(src.jobs[config.TickName], h), Daily: summarize(src.jobs[config.DailyName], h)}
	if src.incidents(config.TickName, h.Since, report.Tick) != nil || src.incidents(config.DailyName, h.Since, report.Daily) != nil || report.Tick.Missing+report.Daily.Missing > 0 {
		report.Status = "partial"
	}
	return report
}
