package review

import (
	"encoding/json"
	"fmt"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"software-factory/config"
	"software-factory/workflow"
)

const factoryRepo = "aethen22org/software-factory"
const repoAPI = "repos/" + factoryRepo + "/"
const jobPrefix = "quality / "

var (
	requiredJobs = []string{"lint-workflow", "coverage", "security", "controls", "sonar", "factory-quality"}
	commit       = regexp.MustCompile(`^[0-9a-f]{40}$`)
	safeField    = regexp.MustCompile(`^[\p{L}\d_./@:+~-]{1,180}$`)
)

type ciReport struct {
	Status   string              `json:"status"`
	Event    string              `json:"event,omitempty"`
	Head     string              `json:"head,omitempty"`
	URL      string              `json:"url,omitempty"`
	Failed   []string            `json:"failed_jobs"`
	Findings []map[string]string `json:"findings"`
}

type repository struct {
	Name string `json:"full_name"`
}

type scheduledRun struct {
	ID                              int64
	Attempt                         int `json:"run_attempt"`
	Event, Path, Status, Conclusion string
	Branch                          string    `json:"head_branch"`
	SHA                             string    `json:"head_sha"`
	Created                         time.Time `json:"created_at"`
	Repository                      repository
	Source                          repository `json:"head_repository"`
}

func (r scheduledRun) valid(event string) bool {
	return r.ID > 0 && r.Attempt > 0 && r.Event == event && r.Branch == "main" &&
		r.Path == workflow.Path && commit.MatchString(r.SHA) && strings.EqualFold(r.Repository.Name, factoryRepo) &&
		strings.EqualFold(r.Source.Name, factoryRepo)
}

// A manual run can fill a gap, never conceal a pending or failed schedule.
func mainCI(cfg config.Config, gh command, now time.Time) ciReport {
	now = now.In(madrid)
	report := eventCI(cfg, gh, now, "schedule")
	if !report.missing() {
		return report
	}
	fallback := eventCI(cfg, gh, now, "workflow_dispatch")
	if fallback.missing() {
		return report
	}
	return fallback
}

func (r ciReport) missing() bool { return r.Status == "missing" || r.Status == "stale" }

const qualityAPI = repoAPI + "actions/workflows/quality.yml"

func eventCI(cfg config.Config, gh command, now time.Time, event string) ciReport {
	result := ciReport{Status: "unavailable", Failed: []string{}, Findings: []map[string]string{}}
	var runs struct {
		Count *int           `json:"total_count"`
		Runs  []scheduledRun `json:"workflow_runs"`
	}
	if !readJSON(gh, &runs, "api", qualityAPI+"/runs?branch=main&event="+event+"&per_page=1") {
		return result
	}
	if runs.Count != nil && *runs.Count == 0 && runs.Runs != nil && len(runs.Runs) == 0 {
		result.Status = "missing"
		return result
	}
	if len(runs.Runs) != 1 || !runs.Runs[0].valid(event) {
		return result
	}
	run := runs.Runs[0]
	result.Event = event
	result.Head = run.SHA
	result.URL = fmt.Sprintf("https://github.com/%s/actions/runs/%d", factoryRepo, run.ID)
	if run.Created.IsZero() || run.Created.After(now) {
		return result
	}
	if run.Created.In(now.Location()).Format(time.DateOnly) != now.Format(time.DateOnly) {
		result.Status = "stale"
		return result
	}
	sha := mainHead(gh)
	if sha == "" {
		return result
	}
	if sha != run.SHA {
		result.Status = "stale"
		return result
	}
	if !trustedMain(cfg, gh, sha) {
		return result
	}
	if run.Status != "completed" {
		result.Status = "pending"
		return result
	}
	result.complete(gh, run)
	return result
}

func mainHead(gh command) string {
	var ref struct{ Object struct{ SHA string } }
	if !readJSON(gh, &ref, "api", repoAPI+"git/ref/heads/main") || !commit.MatchString(ref.Object.SHA) {
		return ""
	}
	return ref.Object.SHA
}

func trustedMain(cfg config.Config, gh command, sha string) bool {
	var caller workflow.Content
	pin, err := workflow.Pin(cfg, factoryRepo)
	return sha != "" && err == nil && readJSON(gh, &caller, "api", repoAPI+"contents/"+workflow.Path+"?ref="+sha) && workflow.Verify(caller, pin) == nil
}

func jobResults(gh command, run scheduledRun) map[string]string {
	var page struct {
		Count *int `json:"total_count"`
		Jobs  []struct {
			Name, Status, Conclusion string
			RunID                    int64  `json:"run_id"`
			Attempt                  *int   `json:"run_attempt"`
			SHA                      string `json:"head_sha"`
		} `json:"jobs"`
	}
	route := fmt.Sprintf("%sactions/runs/%d/attempts/%d/jobs?per_page=100", repoAPI, run.ID, run.Attempt)
	if !readJSON(gh, &page, "api", route) || page.Count == nil || page.Jobs == nil || len(page.Jobs) != *page.Count {
		return nil
	}
	jobs := map[string]string{}
	for _, job := range page.Jobs {
		name, ok := strings.CutPrefix(job.Name, jobPrefix)
		_, duplicate := jobs[name]
		if !ok || !slices.Contains(requiredJobs, name) || duplicate || job.RunID != run.ID || job.SHA != run.SHA || job.Status != "completed" ||
			(job.Attempt != nil && *job.Attempt != run.Attempt) {
			return nil
		}
		jobs[name] = job.Conclusion
	}
	return jobs
}

func (report *ciReport) complete(gh command, run scheduledRun) {
	jobs := jobResults(gh, run)
	if jobs == nil {
		return
	}
	for _, name := range requiredJobs {
		if jobs[name] != "success" {
			report.Failed = append(report.Failed, name)
		}
	}
	report.Status = "failed"
	if len(report.Failed) == 0 && run.Conclusion == "success" {
		report.Status = "passed"
	}
	// Artifact names may be reused across attempts.
	if run.Attempt != 1 {
		return
	}
	for _, job := range []string{"security", "sonar"} {
		if jobs[job] == "failure" {
			report.Findings = append(report.Findings, findings(gh, run, job)...)
		}
	}
}

func findings(gh command, run scheduledRun, job string) []map[string]string {
	folder, err := os.MkdirTemp("", "factory-report-")
	if err != nil {
		return nil
	}
	defer os.RemoveAll(folder)
	_, err = gh("run", "download", strconv.FormatInt(run.ID, 10), "--repo", factoryRepo, "--name", job+"-report", "--dir", folder)
	if err != nil {
		return nil
	}
	root, err := os.OpenRoot(folder)
	if err != nil {
		return nil
	}
	defer root.Close()
	name := "quality.json"
	if job == "sonar" {
		name = "sonar.json"
	}
	info, err := root.Lstat(name)
	if err != nil || !info.Mode().IsRegular() || info.Size() > 4_000_000 {
		return nil
	}
	data, err := root.ReadFile(name)
	var report struct {
		Head             string
		Findings, Issues []map[string]any
	}
	if err != nil || json.Unmarshal(data, &report) != nil || report.Head != run.SHA {
		return nil
	}
	if job == "sonar" {
		return selected(report.Issues, true)
	}
	return selected(report.Findings, false)
}

// Keep raw scanner output, free-form messages and source snippets out of the reviewer input.
func selected(rows []map[string]any, sonar bool) []map[string]string {
	var result []map[string]string
	for _, row := range rows {
		if value := row["exception"]; value != nil && value != "" && value != false {
			continue
		}
		fields := selectedFields(row, sonar)
		if len(fields) != 0 {
			result = append(result, fields)
		}
		if len(result) == 8 {
			break
		}
	}
	return result
}
func selectedFields(row map[string]any, sonar bool) map[string]string {
	fields := map[string]string{}
	for _, key := range []string{"tool", "rule", "path", "package", "version"} {
		if value, ok := row[key].(string); ok && safeField.MatchString(value) {
			fields[key] = value
		}
	}
	if sonar {
		fields["tool"] = "sonar"
	}

	return fields
}
