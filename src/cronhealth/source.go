// Package cronhealth collects bounded diagnostics for the two factory jobs.
// Hermes owns the source databases. Only the local measurements are writable.
package cronhealth

import (
	"database/sql"
	"errors"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"

	_ "github.com/ncruces/go-sqlite3/driver"
	"software-factory/config"
)

const (
	completed  = "completed"
	failed     = "failed"
	missed     = "missed"
	suppressed = "suppressed"
)

type run struct {
	Job                     string
	Started, Finished       time.Time
	Status, Delivery, Cause string
	DelayMS, DurationMS     int64
	Activity                activity
	MissingActivity         bool      `json:",omitempty"`
	DeliveryChanged         time.Time `json:",omitzero"`
}

var errUnavailable = errors.New("cron history unavailable")

func readOnly(path string) (*sql.DB, error) {
	if !filepath.IsAbs(path) || config.Redirected(path) || config.Redirected(filepath.Dir(path)) {
		return nil, errUnavailable
	}
	info, err := os.Stat(path)
	if err != nil || !info.Mode().IsRegular() {
		return nil, errUnavailable
	}
	uri := url.URL{Path: filepath.ToSlash(path)}
	return sql.Open("sqlite3", "file:"+uri.EscapedPath()+"?mode=ro&_pragma=query_only(1)&_pragma=busy_timeout(500)")
}

// Never copy a scheduler error or an arbitrary model response into logs.
func cause(message string) string {
	message = strings.ToLower(message)
	switch {
	case strings.Contains(message, "permission denied"), strings.Contains(message, "approval required"), strings.Contains(message, "access denied"):
		return "permission"
	case strings.Contains(message, "script"):
		return "script"
	case strings.Contains(message, "provider"), strings.Contains(message, "model"), strings.Contains(message, "rate limit"), strings.Contains(message, "429"):
		return "model_or_provider"
	case strings.Contains(message, "agent"):
		return "agent"
	default:
		return "other"
	}
}

func parseRun(rows *sql.Rows) (string, run, error) {
	var r run
	var id, scheduled, started, finished, message string
	err := rows.Scan(&id, &r.Job, &r.Status, &r.Delivery, &scheduled, &started, &finished, &message)
	if err != nil || id == "" {
		return "", r, errUnavailable
	}
	r.Finished, err = time.Parse(time.RFC3339Nano, finished)
	if err != nil {
		return "", r, errUnavailable
	}
	r.Started, _ = time.Parse(time.RFC3339Nano, started)
	if !r.Started.IsZero() {
		r.DurationMS = max(0, r.Finished.Sub(r.Started).Milliseconds())
		if due, err := time.Parse(time.RFC3339Nano, scheduled); err == nil {
			r.DelayMS = max(0, r.Started.Sub(due).Milliseconds())
		}
	}
	if r.Status == failed {
		r.Cause = cause(message)
	}
	switch r.Delivery {
	case "delivered", "failed", "queued", "not_configured", "suppressed", "suppressed_acked", "":
	default:
		r.Delivery = "unknown"
	}
	return id, r, nil
}

type source struct {
	jobs                 map[string]config.CronJob
	executions, sessions *sql.DB
}

func open(home string) (source, error) {
	jobs, err := config.FactoryJobs(home)
	tick, daily := jobs[config.TickName], jobs[config.DailyName]
	if err != nil || tick.ID == "" || daily.ID == "" || tick.ID == daily.ID || tick.Monitor != "factory-scan.sh" || daily.Script != "daily-review-job.sh" {
		return source{}, errUnavailable
	}
	db, err := readOnly(filepath.Join(home, "cron", "executions.db"))
	if err != nil {
		return source{}, err
	}
	sessions, _ := readOnly(filepath.Join(home, "state.db"))
	return source{jobs, db, sessions}, nil
}

func (s source) close() {
	_ = s.executions.Close()
	if s.sessions != nil {
		_ = s.sessions.Close()
	}
}

func (s source) collect(h *history, now time.Time) error {
	rows, err := s.executions.Query(`SELECT id,job_id,status,coalesce(delivery_outcome,''),coalesce(scheduled_instant,''),
 coalesce(started_at,''),finished_at,coalesce(error,'') FROM executions
 WHERE job_id IN (?,?) AND finished_at IS NOT NULL AND status IN ('completed','failed','missed','unknown','cancelled')`,
		s.jobs[config.TickName].ID, s.jobs[config.DailyName].ID)
	if err != nil {
		return err
	}
	defer rows.Close()
	waiting := make(map[string]bool)
	for id, r := range h.Runs {
		if r.Delivery == "queued" {
			waiting[id] = true
		}
	}
	for rows.Next() {
		id, r, err := parseRun(rows)
		if err != nil {
			return err
		}
		previous, seen := h.Runs[id]
		delete(waiting, id)
		if (!seen && r.Finished.Before(h.Since)) || r.Finished.After(now) {
			continue
		}
		s.measure(&r, previous, id, now)
		h.Runs[id] = r
	}
	if err := rows.Err(); err != nil {
		return err
	}
	for id := range waiting {
		// The scheduler rotated this record before the outcome was observed.
		r := h.Runs[id]
		r.Delivery, r.DeliveryChanged = "unknown", now
		h.Runs[id] = r
	}
	return nil
}

func (s *source) measure(r *run, previous run, id string, now time.Time) {
	if previous.Job == r.Job {
		r.DeliveryChanged = previous.DeliveryChanged
		if previous.Delivery == "queued" && (r.Delivery == failed || r.Delivery == "unknown") {
			r.DeliveryChanged = now
		}
		if !previous.MissingActivity {
			r.Activity = previous.Activity
			return
		}
	}
	if r.Started.IsZero() {
		return
	}
	r.MissingActivity = true
	if s.sessions != nil {
		a, err := activityFor(s.sessions, r.Job, id)
		if err != nil {
			// A locked or incompatible session store should cost one failed read per scan.
			s.sessions = nil
			return
		}
		r.Activity, r.MissingActivity = a, false
	}
}
