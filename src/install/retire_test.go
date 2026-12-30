package install

import (
	"path/filepath"
	"testing"

	"software-factory/config"
)

func TestRetireCronAdapters(t *testing.T) {
	root := t.TempDir()
	cfg := config.Config{Home: filepath.Join(root, "hermes"), Root: root, State: filepath.Join(root, "state")}
	const scan = "scripts/factory-scan.py"
	const daily = "scripts/daily-review-job.py"
	old := map[string][]byte{
		scan:                           []byte("old scan"),
		daily:                          []byte("old daily"),
		"src/cron/factory-scan.py":     []byte("scan"),
		"src/cron/daily-review-job.py": []byte("daily"),
		"src/cron/factory_entry.py":    []byte("entry"),
		"src/cron/hermes_review.py":    []byte("review"),
		"src/cron/unknown.py":          []byte("other"),
	}
	for _, tc := range []struct{ name, body, tip string }{
		{scan, "scan", adapterTip},
		{daily, "daily", adapterTip},
		{"scripts/factory_entry.py", "entry", adapterTip},
		{"scripts/hermes_review.py", "review", adapterTip},
		{scan, "old scan", legacyTip},
		{daily, "old daily", legacyTip},
		{scan, "scan with user edits", ""},
		{daily, "scan", ""},
		{scan, "", ""},
		{"scripts/unknown.py", "other", ""},
		{"src/cron/factory-scan.py", "scan", ""},
	} {
		path := write(t, cfg.Home, tc.name, tc.body)
		p := &plan{pending: map[string]string{tc.name: path}, retire: map[string]string{}}
		if err := p.matchLegacy(cfg, old); err != nil {
			t.Fatal(err)
		}
		if tc.tip == "" {
			if len(p.retire) != 0 || len(p.blockers) != 1 {
				t.Errorf("unverified file accepted: %s %q", tc.name, tc.body)
			}
			continue
		}
		want := filepath.Join(cfg.State, "retired-python", tc.tip, tc.name)
		if p.retire[tc.name] != want || len(p.blockers) != 0 {
			t.Errorf("%s %q: expected %s, got %v %v", tc.name, tc.body, want, p.retire, p.blockers)
		}
	}
}
