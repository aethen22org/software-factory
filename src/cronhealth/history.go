package cronhealth

import (
	"encoding/json"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"time"

	"software-factory/config"
)

type history struct {
	Since time.Time
	Runs  map[string]run
}

func cachePath(cfg config.Config) string {
	return filepath.Join(filepath.Dir(cfg.Progress), "cron-history.json")
}

func load(path string, since time.Time) (history, error) {
	var h history
	if config.Redirected(path) {
		return h, errUnavailable
	}
	b, err := os.ReadFile(filepath.Clean(path))
	if errors.Is(err, os.ErrNotExist) {
		return history{Since: since, Runs: map[string]run{}}, nil
	}
	if err != nil || json.Unmarshal(b, &h) != nil || h.Since.IsZero() || h.Runs == nil {
		return h, errUnavailable
	}
	return h, nil
}

// Confirm both publication and completion. A failed daily agent can leave a
// valid report on disk, and a dry run must never spend the evidence.
func (h *history) retire(dir, dailyID string) {
	var published struct {
		Health Report `json:"cron_health"`
	}
	b, err := os.ReadFile(filepath.Clean(filepath.Join(dir, "daily-report.json")))
	if err != nil || json.Unmarshal(b, &published) != nil {
		return
	}
	through := published.Health.Through
	if (published.Health.Status != "ok" && published.Health.Status != "partial") || !through.After(h.Since) {
		return
	}
	for _, r := range h.Runs {
		if r.Job == dailyID && r.Status == completed && !r.Started.IsZero() && !through.Before(r.Started) && !through.After(r.Finished) {
			h.Since = through
			// Queued deliveries can fail after publication. Retain the outcome
			// for the next report without recounting the original execution.
			maps.DeleteFunc(h.Runs, func(_ string, r run) bool {
				return r.Finished.Before(through) && r.Delivery != "queued" && r.DeliveryChanged.Before(through)
			})
			return
		}
	}
}

// Capture runs on the existing installed monitor. Hermes keeps only 1,000
// terminal executions across all jobs; merge by execution ID before rotation.
func Capture(cfg config.Config) error {
	if !cfg.Installed || config.WorkerContext(cfg) {
		return errUnavailable
	}
	path := cachePath(cfg)
	return config.WithLock(path+".lock", 0, func() error {
		now := time.Now().UTC()
		h, err := load(path, now.Add(-24*time.Hour))
		if err != nil {
			return err
		}
		src, err := open(cfg.Home)
		if err != nil {
			return err
		}
		defer src.close()
		if err = src.collect(&h, now); err != nil {
			return err
		}
		h.retire(filepath.Dir(path), src.jobs[config.DailyName].ID)
		return config.WriteJSON(path, h)
	})
}
