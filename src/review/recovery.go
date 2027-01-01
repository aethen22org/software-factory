package review

import (
	"errors"
	"os"
	"path/filepath"
	"time"
	_ "time/tzdata"

	"software-factory/config"
)

var madrid, _ = time.LoadLocation("Europe/Madrid")

// EnsureMainCI runs only from the verified, enabled monitor. A preview or
// worker must never dispatch a workflow. Late wake-ups can also catch up.
func EnsureMainCI(cfg config.Config) error {
	if !cfg.Installed || config.WorkerContext(cfg) || os.Getenv("FACTORY_AUDIT") != "" || os.Getenv("CI") != "" {
		return nil
	}
	return ensureMainCI(cfg, github, time.Now().In(madrid))
}

func ensureMainCI(cfg config.Config, gh command, now time.Time) error {
	if now.Hour()*60+now.Minute() < 8*60+15 {
		return nil
	}
	path := filepath.Join(cfg.State, "main-ci.date")
	return config.WithLock(path+".lock", 0, func() error {
		today := now.Format(time.DateOnly)
		last, err := os.ReadFile(filepath.Clean(path))
		if err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
		if string(last) == today {
			return nil
		}
		if err := checkOrDispatch(cfg, gh, now); err != nil {
			return err
		}
		return config.WriteFile(path, []byte(today))
	})
}

func checkOrDispatch(cfg config.Config, gh command, now time.Time) error {
	r := mainCI(cfg, gh, now)
	if r.Status == "unavailable" {
		return errors.New("cannot verify main workflow history")
	}
	if !r.missing() {
		return nil
	}
	if !trustedMain(cfg, gh, mainHead(gh)) {
		return errors.New("unverified main workflow")
	}
	if _, err := gh("api", "--method", "POST", qualityAPI+"/dispatches", "-f", "ref=main"); err != nil {
		return errors.New("cannot request main quality workflow")
	}
	return nil
}
