package review

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"software-factory/config"
	"software-factory/workflow"
)

const oldTime = "2026-01-15T07:02:00Z"
const nowTime = "2026-01-16T07:02:00Z"

var now = time.Date(2026, 1, 16, 9, 0, 0, 0, time.FixedZone("local", 3600))
var head = strings.Repeat("a", 40)
var other = strings.Repeat("b", 40)

type obj = map[string]any

type fixture struct {
	cfg       config.Config
	data      map[string]any
	row       obj
	jobs      []obj
	artifacts map[string][]byte
}

const runsRoute = repoAPI + "actions/workflows/quality.yml/runs?branch=main&event=schedule&per_page=1"
const refRoute = repoAPI + "git/ref/heads/main"
const jobsRoute = repoAPI + "actions/runs/123/attempts/1/jobs?per_page=100"

func setup(t *testing.T) *fixture {
	t.Chdir(t.TempDir())
	t.Helper()
	root := t.TempDir()
	caller := []byte("trusted workflow")
	f := &fixture{
		cfg:       config.Config{Root: root, Progress: filepath.Join(root, "progress.jsonl"), CIRepositories: map[string]string{factoryRepo: fmt.Sprintf("%x", sha256.Sum256(caller))}, Raw: obj{}},
		data:      map[string]any{},
		artifacts: map[string][]byte{},
	}
	f.row = obj{"id": 123, "run_attempt": 1, "head_sha": head, "head_branch": "main", "repository": obj{"full_name": factoryRepo}, "head_repository": obj{"full_name": factoryRepo}, "path": workflow.Path, "event": "schedule", "created_at": nowTime, "status": "completed", "conclusion": "success"}
	f.data[runsRoute] = obj{"total_count": 1, "workflow_runs": []obj{f.row}}
	f.data[dispatchRoute] = obj{"total_count": 0, "workflow_runs": []obj{}}
	f.data[refRoute] = obj{"object": obj{"sha": head}}
	f.data[repoAPI+"contents/"+workflow.Path+"?ref="+head] = workflow.Content{Type: "file", Path: workflow.Path, Encoding: "base64", Content: base64.StdEncoding.EncodeToString(caller)}
	for _, name := range requiredJobs {
		f.jobs = append(f.jobs, obj{"run_id": 123, "run_attempt": 1, "head_sha": head, "name": jobPrefix + name, "status": "completed", "conclusion": "success"})
	}
	f.data[jobsRoute] = obj{"total_count": 6, "jobs": f.jobs}
	return f
}

func (f *fixture) gh(args ...string) ([]byte, error) {
	if args[0] == "api" {
		if data, ok := f.data[args[1]]; ok {
			return json.Marshal(data)
		}
	}
	if len(args) == 9 && slices.Equal(args[:6], []string{"run", "download", "123", "--repo", factoryRepo, "--name"}) && args[7] == "--dir" {
		data, ok := f.artifacts[args[6]]
		if ok {
			path := "quality.json"
			if args[6] == "sonar-report" {
				path = "sonar.json"
			}
			return nil, os.WriteFile(filepath.Join(args[8], path), data, 0600)
		}
	}
	return nil, errors.New("private GitHub diagnostic")
}

func TestIdentityAndFreshness(t *testing.T) {
	for _, tc := range []struct {
		name, want string
		change     func(*fixture)
	}{
		{"pass", "passed", func(f *fixture) {}},
		{"missing", "missing", func(f *fixture) { f.data[runsRoute] = obj{"total_count": 0, "workflow_runs": []obj{}} }},
		{"invalid", "unavailable", func(f *fixture) { f.data[runsRoute] = obj{"total_count": 0, "workflow_runs": nil} }},
		{"unavailable", "unavailable", func(f *fixture) { delete(f.data, runsRoute) }},
		{"not-yet", "pending", func(f *fixture) { f.row["status"] = "queued" }},
		{"old", "stale", func(f *fixture) { f.row["created_at"] = oldTime }},
		{"future", "unavailable", func(f *fixture) { f.row["created_at"] = now.Add(time.Hour) }},
		{"moved", "stale", func(f *fixture) { f.data[refRoute] = obj{"object": obj{"sha": other}} }},
		{"no-ref", "unavailable", func(f *fixture) { delete(f.data, refRoute) }},
		{"event", "unavailable", func(f *fixture) { f.row["event"] = "pull_request" }},
		{"branch", "unavailable", func(f *fixture) { f.row["head_branch"] = "branch" }},
		{"repo", "unavailable", func(f *fixture) { f.row["repository"] = obj{"full_name": "another/repo"} }},
		{"fork", "unavailable", func(f *fixture) { f.row["head_repository"] = nil }},
		{"path", "unavailable", func(f *fixture) { f.row["path"] = "custom.yml" }},
		{"pin", "unavailable", func(f *fixture) { f.cfg.CIRepositories[factoryRepo] = strings.Repeat("0", 64) }},
		{"wrong job", "unavailable", func(f *fixture) { f.jobs[1]["name"] = "lint-workflow" }},
		{"duplicate", "unavailable", func(f *fixture) { f.jobs[3]["name"] = f.jobs[0]["name"] }},
		{"sha", "unavailable", func(f *fixture) { f.jobs[0]["head_sha"] = other }},
		{"attempt", "unavailable", func(f *fixture) { f.jobs[0]["run_attempt"] = 2 }},
		{"truncated", "unavailable", func(f *fixture) { f.data[jobsRoute] = obj{"total_count": 6, "jobs": f.jobs[:5]} }},
		{"incomplete", "failed", func(f *fixture) { f.data[jobsRoute] = obj{"total_count": 5, "jobs": f.jobs[:5]} }},
		{"skipped", "failed", func(f *fixture) { f.jobs[3]["conclusion"] = "skipped" }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := setup(t)
			tc.change(f)
			r := mainCI(f.cfg, f.gh, now)
			if r.Status != tc.want || strings.Contains(fmt.Sprint(r), "private") {
				t.Fatal(r)
			}
			if r.Status == "passed" && r.URL != "https://github.com/"+factoryRepo+"/actions/runs/123" {
				t.Fatal(r)
			}
		})
	}
}

func TestFailureEvidence(t *testing.T) {
	f := setup(t)
	f.row["conclusion"] = "failure"
	f.jobs[2]["conclusion"] = "failure"
	f.jobs[4]["conclusion"] = "failure"
	rows := []obj{{"tool": "bandit", "exception": "reviewed"}}
	for range 10 {
		rows = append(rows, obj{"tool": "pip-audit", "path": "requirements.txt", "package": "name", "version": "2.0", "rule": "CVE-2000-0001", "detail": "private"})
	}
	f.artifacts["security-report"], _ = json.Marshal(obj{"head": head, "findings": rows})
	f.artifacts["sonar-report"], _ = json.Marshal(obj{"head": head, "issues": []obj{{"path": "bad\ninjection", "rule": "go:S123", "message": "private"}}})
	result := mainCI(f.cfg, f.gh, now)
	if result.Status != "failed" || !slices.Equal(result.Failed, []string{"security", "sonar"}) || len(result.Findings) != 9 {
		t.Fatal(result)
	}
	if result.Findings[0]["tool"] != "pip-audit" || result.Findings[8]["tool"] != "sonar" || result.Findings[8]["path"] != "" || strings.Contains(fmt.Sprint(result), "private") {
		t.Fatal(result)
	}
	f.artifacts["security-report"], _ = json.Marshal(obj{"head": other, "findings": rows})
	f.artifacts["sonar-report"] = []byte("broken")
	if result := mainCI(f.cfg, f.gh, now); result.Status != "failed" || len(result.Findings) > 0 {
		t.Fatal(result)
	}
	delete(f.artifacts, "security-report")
	f.artifacts["sonar-report"] = make([]byte, 4_000_001)
	if result := mainCI(f.cfg, f.gh, now); result.Status != "failed" || len(result.Findings) > 0 {
		t.Fatal(result)
	}
	f.row["run_attempt"] = 2
	f.data[strings.Replace(jobsRoute, "attempts/1", "attempts/2", 1)] = f.data[jobsRoute]
	for _, j := range f.jobs {
		j["run_attempt"] = 2
	}
	f.artifacts["security-report"], _ = json.Marshal(obj{"head": head, "findings": rows})
	if result := mainCI(f.cfg, f.gh, now); result.Status != "failed" || len(result.Findings) > 0 {
		t.Fatal(result)
	}
}
