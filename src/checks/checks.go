// Package checks binds a delivery to its coding attempt and immutable GitHub evidence.
package checks

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"software-factory/config"
	"software-factory/workflow"
)

var (
	ErrWaiting    = errors.New("waiting for CI")
	ErrFailed     = errors.New("verified CI failure")
	ErrUnreadable = errors.New("unreadable evidence")
	oid           = regexp.MustCompile("^[0-9a-f]{40}$")
	errReceipt    = errors.New("missing or ambiguous receipt for current coding delivery")
)

type github func(...string) ([]byte, error)
type record = map[string]any

func get(gh github, target any, args ...string) error {
	data, err := gh(args...)
	if err != nil || json.Unmarshal(data, target) != nil {
		return ErrUnreadable
	}
	return nil
}

type Request struct {
	Repo        string
	Num, PR     int
	Head, Stage string
	Entry       record
	Comments    []record
}

func Verify(cfg config.Config, r Request, gh func(...string) ([]byte, error)) error {
	repo, num, pr, head, stage, entry, comments := r.Repo, r.Num, r.PR, r.Head, r.Stage, r.Entry, r.Comments
	if cfg.Raw["quality"] == nil && cfg.Raw["gate_owner"] != nil && cfg.Raw["owners"] == nil && len(cfg.CIRepositories) == 0 {
		return nil
	}
	if !oid.MatchString(head) || num < 1 || pr < 1 {
		return ErrUnreadable
	}
	enrolled := false
	for name := range cfg.CIRepositories {
		if strings.EqualFold(name, repo) {
			enrolled = true
		}
	}
	lines, err := receipt(cfg, pr, head, entry, comments, enrolled)
	if err != nil {
		return err
	}
	if !enrolled {
		return verifyLocal(cfg, repo, pr, head, lines, gh)
	}
	pin, err := workflow.Pin(cfg, repo)
	if err != nil {
		return err
	}
	if stage == "coding" {
		return nil
	}
	return verifyCI(gh, repo, pr, head, pin)
}

func obj(value any) record  { r, _ := value.(record); return r }
func stamp(v any) time.Time { s, _ := v.(string); t, _ := time.Parse(time.RFC3339Nano, s); return t }
func number(v any) int      { n, _ := strconv.Atoi(fmt.Sprint(v)); return n }

type window struct {
	start, end, review time.Time
	attempt            int
	worker             string
}

func codingWindow(cfg config.Config, entry record, pr int) (window, error) {
	runs := obj(entry["review_runs"])
	coding := obj(runs["coding"])
	w := window{start: stamp(coding["started"]), end: time.Now(), review: stamp(obj(runs["review"])["started"]), attempt: number(entry["coding_attempt"])}
	if entry["coding_attempt"] == nil && (entry["stage"] == "coding" || entry["stage"] == nil && entry["lock"] == "factory:working-coding") {
		w.attempt = number(entry["run_attempt"])
	}
	if w.start.IsZero() || w.attempt < 1 || coding["pr"] != nil && number(coding["pr"]) != pr {
		return w, ErrUnreadable
	}
	if path, ok := entry["run_out"].(string); ok && path != "" {
		if info, err := os.Stat(filepath.Clean(path)); err == nil && info.Mode().IsRegular() {
			w.end = info.ModTime()
		}
	}
	w.worker, _ = cfg.Raw["worker_login"].(string)
	if w.worker == "" {
		w.worker, _ = cfg.Raw["gate_owner"].(string)
	}
	if w.worker == "" {
		w.worker = "aethen22"
	}
	return w, nil
}

func (w window) post(row record) ([]string, time.Time, error) {
	if obj(row["user"]) == nil {
		return nil, time.Time{}, ErrUnreadable
	}
	login, _ := obj(row["user"])["login"].(string)
	body, _ := row["body"].(string)
	at := stamp(row["created_at"])
	if !strings.EqualFold(login, w.worker) || !at.After(w.start) || at.After(w.end) || row["updated_at"] != row["created_at"] {
		return nil, at, nil
	}
	const marker = "<!-- factory-bot -->"
	lines := strings.Split(strings.TrimRight(strings.ReplaceAll(body, "\r\n", "\n"), " \t\n"), "\n")
	if len(lines) < 2 || lines[len(lines)-1] != marker || strings.Count(body, marker) != 1 || strings.Contains(body, "<!-- factory-bot ping -->") {
		return nil, at, nil
	}
	return lines, at, nil
}

func receipt(cfg config.Config, pr int, head string, entry record, comments []record, ci bool) ([]string, error) {
	w, err := codingWindow(cfg, entry, pr)
	if err != nil || comments == nil {
		return nil, ErrUnreadable
	}
	var selected []string
	var selectedAt time.Time
	delivered := false
	for _, row := range comments {
		lines, at, err := w.post(row)
		if err != nil {
			return nil, err
		}
		if lines == nil {
			continue
		}
		if codingPost(lines, w.attempt, pr) {
			delivered = validDelivery(lines, head, at, w.review, ci || hasReceipt(selected, selectedAt, at))
		} else if !ci && strings.HasPrefix(lines[0], "Factory quality:") && strings.HasSuffix(lines[0], " N="+head) {
			if !validReceipt(lines, head) {
				return nil, errReceipt
			}
			selected, selectedAt, delivered = lines, at, false
		}
	}
	if !delivered {
		return nil, errReceipt
	}
	if ci {
		return nil, nil
	}
	return approvedReceipt(selected, head)
}
func hasReceipt(lines []string, selectedAt, at time.Time) bool {
	return lines != nil && !at.Before(selectedAt)
}

func approvedReceipt(selected []string, head string) ([]string, error) {
	if len(selected) == 0 || selected[0] != "Factory quality: ok N="+head {
		return nil, errReceipt
	}
	return selected, nil
}
func codingPost(lines []string, attempt, pr int) bool {
	return strings.HasPrefix(lines[0], "Factory coding:") && len(lines) >= 4 && lines[1] == fmt.Sprintf("Attempt %d: PR #%d", attempt, pr)
}

var toolID = regexp.MustCompile(`^[a-zA-Z0-9_-]+$`)

// BlockedTools only accepts the current worker's unedited local gate report
// within this attempt. Older failures cannot park a freshly provisioned job.
func BlockedTools(cfg config.Config, req Request) map[string]string {
	w, err := codingWindow(cfg, req.Entry, req.PR)
	if err != nil {
		return nil
	}
	for _, post := range slices.Backward(req.Comments) {
		lines, _, err := w.post(post)
		if err != nil || !validReceipt(lines, req.Head) || !strings.HasSuffix(lines[0], " N="+req.Head) {
			continue
		}
		if lines[0] != "Factory quality: blocked N="+req.Head {
			return nil
		}
		blockers := map[string]string{}
		for tool := range strings.SplitSeq(strings.TrimPrefix(lines[4], "Tools: "), ",") {
			id, blocked := strings.CutSuffix(strings.TrimSpace(tool), "=blocked")
			if blocked && toolID.MatchString(id) {
				blockers[id] = "local quality tool blocked: " + id
			}
		}
		return blockers
	}
	return nil
}
func validDelivery(lines []string, head string, at, review time.Time, qualified bool) bool {
	return qualified && lines[0] == "Factory coding: N="+head && (review.IsZero() || !at.After(review)) && !slices.ContainsFunc(lines, func(s string) bool { return strings.HasPrefix(s, "Factory blocker:") }) && strings.TrimSpace(strings.Join(lines[2:len(lines)-1], "")) != ""
}
func validReceipt(lines []string, head string) bool {
	if len(lines) < 8 || lines[1] != "Factory head: "+head || strings.TrimSpace(strings.Join(lines[6:len(lines)-1], "")) == "" {
		return false
	}
	for _, line := range lines[6 : len(lines)-1] {
		for _, prefix := range []string{"Factory quality:", "Factory head:", "Languages:", "Coverage:", "Tools:", "Exceptions:"} {
			if strings.HasPrefix(strings.TrimSpace(line), prefix) {
				return false
			}
		}
	}
	return true
}

type run struct {
	ID                              int64
	Attempt                         int                    `json:"run_attempt"`
	Head                            string                 `json:"head_sha"`
	Repo                            repository             `json:"repository"`
	Source                          repository             `json:"head_repository"`
	Pulls                           []struct{ Number int } `json:"pull_requests"`
	Event, Path, Status, Conclusion string
}
type repository struct {
	FullName string `json:"full_name"`
}
type job struct {
	Name, Status, Conclusion string
	RunID                    int64  `json:"run_id"`
	Attempt                  *int   `json:"run_attempt"`
	Head                     string `json:"head_sha"`
}

func verifyCI(gh github, repo string, pr int, head, pin string) error {
	root := "repos/" + repo
	var data struct {
		Count *int  `json:"total_count"`
		Runs  []run `json:"workflow_runs"`
	}
	if get(gh, &data, "api", root+"/actions/runs?event=pull_request&head_sha="+head+"&per_page=100") != nil || data.Count == nil || *data.Count != len(data.Runs) {
		return ErrUnreadable
	}
	latest, err := latestRun(data.Runs)
	if err != nil {
		return err
	}
	if latest.Event != "pull_request" || latest.Head != head || latest.Attempt < 1 || !strings.EqualFold(latest.Repo.FullName, repo) || !strings.EqualFold(latest.Source.FullName, repo) ||
		!slices.ContainsFunc(latest.Pulls, func(p struct{ Number int }) bool { return p.Number == pr }) {
		return errors.New("CI does not match PR and head")
	}
	if slices.Contains([]string{"waiting", "queued", "pending", "requested", "in_progress"}, latest.Status) {
		return ErrWaiting
	}
	if latest.Status != "completed" || (latest.Conclusion != "success" && latest.Conclusion != "failure") {
		return errors.New("CI did not succeed")
	}
	var caller workflow.Content
	if get(gh, &caller, "api", root+"/contents/"+workflow.Path+"?ref="+head) != nil {
		return ErrUnreadable
	}
	if err := workflow.Verify(caller, pin); err != nil {
		return err
	}
	return verifyJob(gh, root, latest)
}
func verifyJob(gh github, root string, r run) error {
	var page struct {
		Jobs  []job
		Count *int `json:"total_count"`
	}
	url := fmt.Sprintf("%s/actions/runs/%d/attempts/%d/jobs?per_page=100", root, r.ID, r.Attempt)
	if get(gh, &page, "api", url) != nil || page.Count == nil || *page.Count != len(page.Jobs) {
		return ErrUnreadable
	}
	count := 0
	for _, j := range page.Jobs {
		if j.Name != "quality / factory-quality" {
			continue
		}
		count++
		if j.RunID != r.ID || j.Head != r.Head || j.Attempt != nil && *j.Attempt != r.Attempt || j.Status != "completed" || j.Conclusion != r.Conclusion {
			return errors.New("invalid aggregate job")
		}
	}
	if count != 1 {
		return errors.New("missing or ambiguous aggregate job")
	}
	// Only a verified failure of the pinned workflow and its aggregate can authorize rework.
	if r.Conclusion == "failure" {
		return ErrFailed
	}
	return nil
}

func latestRun(list []run) (run, error) {
	var latest run
	for _, row := range list {
		if row.ID < 1 {
			return latest, ErrUnreadable
		}
		if row.Path == workflow.Path && row.ID > latest.ID {
			latest = row
		}
	}
	if latest.ID == 0 {
		return latest, errors.New("missing CI run")
	}
	return latest, nil
}
