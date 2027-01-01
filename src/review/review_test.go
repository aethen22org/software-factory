package review

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"software-factory/config"
)

func readReport(t *testing.T, cfg config.Config) daily {
	t.Helper()
	var report daily
	data, err := os.ReadFile(filepath.Join(filepath.Dir(cfg.Progress), "daily-report.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(data, &report); err != nil {
		t.Fatal(err)
	}
	return report
}

const auditText = "DRIFT skills/x\nASSERT-DRIFT runtime/cron-tick.yaml enabled\nUSER-PATHS {\"scripts/owner\":[\"scripts/owner/a\",\"scripts/owner/b\"]}\nUSER-CONFIG scripts/owner files=2\nDRIFT-DETAIL skills/x +1/-0 unnamed\nunfiltered private diagnostic\n"

func TestStageRequiresMatchingAttempt(t *testing.T) {
	events := []event{
		{Kind: "spawn", Item: "org/x#2", Stage: "coding", Attempt: json.RawMessage("0"), Status: "ok", Skills: []any{"factory-coding"}},
		{Kind: "worker-summary", Item: "org/x#2", Stage: "coding", Attempt: json.RawMessage("0"), Duration: 42},
	}
	for _, tc := range []struct {
		attempt json.RawMessage
		avg     float64
		source  string
	}{
		{nil, 0, "unknown"},
		{json.RawMessage(`"0"`), 0, "unknown"},
		{json.RawMessage("0"), 42, "observed"},
	} {
		stage := event{Kind: "stage", Item: "org/x#2", Stage: "coding", Attempt: tc.attempt, Status: "ok"}
		report := daily{Health: map[string]*stageHealth{}}
		report.summarize(config.Config{}, io.Discard, events, []event{stage})
		h := report.Health["coding"]
		if h.N != 1 || h.Avg != tc.avg || len(h.Skills) != 1 || h.Skills[0].Source != tc.source {
			t.Errorf("attempt %q: %+v", tc.attempt, h)
		}
	}
}

func TestDailyHealth(t *testing.T) {
	f := setup(t)
	f.cfg.Raw["host_packages"] = obj{"missing-tool-for-fixture": obj{}}
	f.cfg.State = filepath.Join(f.cfg.Root, "state")
	f.cfg.Ledger = filepath.Join(f.cfg.State, "ledger.json")
	f.cfg.Raw["stage_skills"] = obj{"coding": []any{"factory-coding"}, "review": []any{"../invalid"}}
	f.cfg.Raw["assert_surface"] = obj{"runtime/cron-tick.yaml": "live_jobs"}
	f.cfg.Raw["cleanup_mode"] = "apply"
	t.Setenv("FACTORY_DAILY", "")
	var log strings.Builder
	log.WriteString("malformed\n{}\n")
	write := func(row obj) {
		if row["ts"] == nil {
			row["ts"] = nowTime
		}
		raw, err := json.Marshal(row)
		if err != nil {
			t.Fatal(err)
		}
		fmt.Fprintln(&log, string(raw))
	}
	write(obj{"kind": "tick", "ts": "2026-01-16T08:00:00", "actionable": 2, "errors": 1})
	write(obj{"kind": "provision", "status": "fail", "error": "failed TOKEN=private"})
	write(obj{"kind": "provision", "status": "fail", "error": "old failure", "ts": oldTime})
	write(obj{"kind": "proposal", "item": "org/example#1", "note": "check labels"})
	write(obj{"kind": "drift", "file": "scripts/owner/a", "decision": "keep-runtime"})
	write(obj{"kind": "drift", "file": "runtime/cron-tick.yaml", "decision": "pending"})
	write(obj{"kind": "spawn", "ts": oldTime, "item": "org/x#2", "stage": "coding", "attempt": 1, "skills": []string{"factory-coding", "sql"}, "status": "ok"})
	for _, n := range []any{true, "1", json.RawMessage("1.0"), 2} {
		write(obj{"kind": "worker-summary", "item": "org/x#2", "stage": "coding", "attempt": n, "duration_s": 17})
	}
	for _, n := range []any{0, 86401, 13776, 3} {
		write(obj{"kind": "worker-summary", "ts": oldTime, "item": "org/x#2", "stage": "coding", "attempt": 1, "duration_s": n})
	}
	for n := range 6 {
		write(obj{"kind": "stage", "item": "org/x#2", "stage": "coding", "attempt": n + 1, "duration_s": []any{0, "12", "NaN", true, nil, -1}[n], "error": "tests failed", "worker": "codex", "status": "fail"})
	}
	write(obj{"kind": "stage", "item": "org/x#2", "stage": "review", "attempt": 1, "duration_s": 0, "status": "skipped"})
	write(obj{"kind": "worker-summary", "item": "org/x#2", "stage": "review", "attempt": 1, "duration_s": 42})
	write(obj{"kind": "stage", "item": "org/x#2", "stage": "review", "status": "escalated"})
	write(obj{"kind": "stage", "stage": "review", "ts": "invalid"})
	if err := os.WriteFile(f.cfg.Progress, []byte(log.String()), 0600); err != nil {
		t.Fatal(err)
	}
	var out bytes.Buffer
	self := func(args ...string) ([]byte, error) {
		if !slices.Equal(args, []string{"sync-runtime", "--check", "--user-paths"}) {
			t.Fatalf("unexpected command %v", args)
		}
		return []byte(auditText), nil
	}
	if err := run(f.cfg, nil, &out, f.gh, self, now); err != nil {
		t.Fatal(err)
	}
	r := readReport(t, f.cfg)
	if r.Host.Status != "blocked" || len(r.Host.Issues) != 1 || !strings.Contains(r.Host.Issues[0], "missing-tool-for-fixture") || r.Host.Failures != 1 || strings.Contains(r.Host.LastFailure, "private") || !strings.Contains(out.String(), "host_tools ") {
		t.Fatal(r.Host)
	}
	if r.Hours != 24 || r.Ticks != 1 || r.Stages != 8 || r.CI.Status != "passed" || r.Drift.Pending != 1 || r.Drift.Paths != 1 || r.Drift.Roots != 1 || len(r.Drift.Files) != 3 {
		t.Fatal(r)
	}
	c := r.Health["coding"]
	if c.N != 6 || c.Fail != 6 || c.Avg != 6894 || len(c.Skills) != 2 || c.Skills[0].Source != "candidate" || c.Skills[0].Count != 5 || c.Skills[1].Source != "observed" || c.Skills[1].Paths[1] != "skills/sql/SKILL.md" {
		t.Fatal(c)
	}
	if h := r.Health["review"]; h.Avg != 0 || h.Escalated != 1 || h.Skills[0].Source != "unknown" {
		t.Fatal(h)
	}
	if !slices.Equal(r.Stalled, []string{"org/x#2/coding"}) || r.Stalls[0].Count != 6 || r.Errors[0].Count != 6 {
		t.Fatal(r)
	}
	for _, marker := range []string{"ticks actionable=1 tick_errors=1", "stage coding n=6 fail=6 escalated=0 avg_s=6894 workers={'codex': 6} CHOKEPOINT:failure-rate CHOKEPOINT:slow", "observed x1 skills/factory-coding/SKILL.md,skills/sql/SKILL.md", "CHOKEPOINT:stalled", "error x6", "proposals filed in window=1", "proposal org/example#1 check labels", "main_ci", "DRIFT skills/x", "DRIFT-DETAIL skills/x +1/-0 unnamed", "cleanup off"} {
		if !strings.Contains(out.String(), marker) {
			t.Errorf("missing %q in %s", marker, out.String())
		}
	}
	if strings.Contains(out.String(), "private") {
		t.Error("raw diagnostics in report")
	}
}

func TestDispatchFailures(t *testing.T) {
	cfg := config.Config{Raw: obj{"stage_skills": obj{"coding": []any{"factory-coding"}}}}
	events := []event{
		{Kind: "tick", Errors: 2},
		{Kind: "tick", Errors: 1},
		{Kind: "spawn", Status: "ok", Stage: "coding", Error: "ignore"},
		{Kind: "merge", Status: "ok", Error: "ignore"},
		{Kind: "spawn", Status: "fail", Stage: "coding", Error: "denied\nGH_TOKEN=private"},
		{Kind: "spawn", Status: "fail", Stage: "coding", Error: "denied\nGH_TOKEN=other"},
		{Kind: "merge", Status: "fail", Error: "denied\nGH_TOKEN=private"},
		{Kind: "stage", Stage: "coding", Status: "ok", Duration: 12},
	}
	report := daily{Health: map[string]*stageHealth{}}
	var out bytes.Buffer
	report.summarize(cfg, &out, events, events)
	data, err := json.Marshal(report)
	if err != nil || !bytes.Contains(data, []byte(`"tick_errors":3`)) || !strings.Contains(out.String(), "tick_errors=3") {
		t.Fatal(err, string(data), out.String())
	}
	if h := report.Health["coding"]; report.Stages != 1 || len(report.Health) != 1 || h.N != 1 || h.Fail != 0 || h.Avg != 12 {
		t.Fatal(report)
	}
	if len(report.Errors) != 2 {
		t.Fatal(report.Errors)
	}
	spawn, merge := report.Errors[0], report.Errors[1]
	if spawn.Count != 2 || spawn.Error != "spawn failed: denied <redacted>" || spawn.Skills[0].Source != "candidate" || spawn.Skills[0].Stage != "coding" {
		t.Fatal(spawn)
	}
	if merge.Count != 1 || merge.Error != "merge failed: denied <redacted>" || merge.Skills[0].Stage != "merge" {
		t.Fatal(merge)
	}
	if strings.Contains(out.String(), "private") || !strings.Contains(out.String(), "error x2 "+spawn.Error) || !strings.Contains(out.String(), "error x1 "+merge.Error) {
		t.Fatal(out.String())
	}
}

func TestLabelBootstrap(t *testing.T) {
	f := setup(t)
	f.cfg.Raw["owners"] = obj{"personal": "me", "org": "group"}
	f.cfg.Raw["working_labels"] = obj{"test": "lock", "coding": "coding"}
	responses := map[string]string{
		"repo list me --json nameWithOwner --limit 1000":           `[{"nameWithOwner":"me/a"}]`,
		"api --paginate --slurp orgs/group/repos?per_page=100":     `[[{"full_name":"group/a"},{"full_name":"group/b"}],[{"full_name":"group/c"}]]`,
		"api --paginate --slurp repos/me/a/labels?per_page=100":    `[[{"name":"coding"}],[{"name":"lock"}]]`,
		"api --paginate --slurp repos/group/a/labels?per_page=100": `[[{"name":"coding"}]]`,
		"api --paginate --slurp repos/group/b/labels?per_page=100": `[null]`,
		"api --paginate --slurp repos/group/c/labels?per_page=100": `[[{}]]`,
	}
	gh := func(args ...string) ([]byte, error) { return []byte(responses[strings.Join(args, " ")]), nil }
	var out bytes.Buffer
	r := labels(f.cfg, gh, &out)
	if r.Repos != 4 || len(r.Gaps) != 1 || r.Gaps["group/a"][0] != "lock" || !slices.Equal(r.Unknown, []string{"group/b", "group/c"}) || strings.Contains(out.String(), "gaps none") {
		t.Fatal(r)
	}
	f.cfg.Raw["working_labels"] = nil
	if got := labels(f.cfg, gh, io.Discard); len(got.Unknown) != 4 {
		t.Fatal(got)
	}
	f.cfg.Raw["working_labels"] = obj{"test": "lock"}
	responses["api --paginate --slurp orgs/group/repos?per_page=100"] = "[[]]"
	out.Reset()
	if got := labels(f.cfg, gh, &out); got.Repos != 1 || !strings.Contains(out.String(), "gaps none") {
		t.Fatal(out.String())
	}
	if got := labels(f.cfg, f.gh, io.Discard); len(got.Unknown) != 2 {
		t.Fatal(got)
	}
}

func TestDriftAnswers(t *testing.T) {
	f := setup(t)
	self := func(args ...string) ([]byte, error) { return []byte(auditText), nil }
	events := []event{
		{Kind: "drift", File: "runtime/cron-tick.yaml", Decision: "keep-runtime"},
		{Kind: "drift", File: "scripts/owner", Decision: "keep-runtime"},
		{Kind: "drift", File: "scripts/owner/c"},
		{Kind: "drift", File: "scripts/other", UserPaths: []string{"scripts/other/item"}},
		{Kind: "drift", File: "scripts/old"},
		{Kind: "drift", File: "runtime/extra.yaml", RuntimeState: "ASSERT-MISSING"},
	}
	r := drift(f.cfg, self, events, io.Discard)
	if r.Pending != 1 || r.Roots != 2 || r.Paths != 2 || len(r.Files) != 7 {
		t.Fatal(r)
	}
	bad := func(args ...string) ([]byte, error) { return []byte("USER-PATHS invalid\n"), nil }
	if drift(f.cfg, bad, nil, io.Discard).Failed == "" || drift(f.cfg, f.gh, nil, io.Discard).Failed == "" {
		t.Error("missing failure")
	}
}

func TestPublishBeforeCleanup(t *testing.T) {
	t.Setenv("GITHUB_ACTIONS", "")
	f := setup(t)
	f.cfg.Raw["cleanup_mode"] = "apply"
	t.Setenv("FACTORY_DAILY", "1")
	t.Setenv("FACTORY_STAGE_WORKER", "")
	f.cfg.State = filepath.Join(f.cfg.Root, "state")
	f.cfg.Ledger = filepath.Join(f.cfg.State, "ledger.json")
	const past = "{\"kind\":\"tick\",\"ts\":\"2020-12-31T12:00:00Z\"}\n"
	if err := os.WriteFile(f.cfg.Progress, []byte(past), 0600); err != nil {
		t.Fatal(err)
	}
	self := func(args ...string) ([]byte, error) {
		return nil, errors.New("audit unavailable")
	}
	preview := []string{"--cleanup", "dry"}
	var out bytes.Buffer
	if err := run(f.cfg, preview, &out, f.gh, self, now); err != nil || !strings.Contains(out.String(), "cleanup mode=dry") {
		t.Fatal(err, out.String())
	}
	file := filepath.Join(f.cfg.Root, "daily-report.json")
	if _, err := os.Stat(file); !os.IsNotExist(err) {
		t.Fatal("preview published report")
	}
	if err := run(f.cfg, nil, &out, f.gh, self, now); err != nil || !strings.Contains(out.String(), "cleanup mode=apply") || readReport(t, f.cfg).Drift.Failed == "" {
		t.Fatal(err, out.String())
	}
	if err := os.WriteFile(f.cfg.Progress, []byte(past), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(file); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(file, 0700); err != nil {
		t.Fatal(err)
	}
	if err := run(f.cfg, nil, io.Discard, f.gh, self, now); err == nil {
		t.Fatal("cleanup after failed publish")
	}
	if data, err := os.ReadFile(f.cfg.Progress); err != nil || string(data) != past {
		t.Fatal("log retention ran before publication")
	}
	t.Setenv("FACTORY_STAGE_WORKER", "1")
	for _, args := range [][]string{{"--cleanup", "apply"}, {"--cleanup", "bogus"}, {"--hours", "-2"}, {"--foo"}} {
		if err := run(f.cfg, args, io.Discard, f.gh, self, now); err == nil {
			t.Fatal("bad options accepted", args)
		}
	}
}
