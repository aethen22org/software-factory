package runner

import (
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"

	"software-factory/workflow"
)

const (
	repository = "aethen22org/software-factory"
	ciLane     = "factory-ci"
	sonarLane  = "factory-sonar"
)

var shaPattern = regexp.MustCompile("^[0-9a-f]{40}$")

type source struct {
	ID   int64
	Name string `json:"full_name"`
}

type run struct {
	ID          int64
	Attempt     int `json:"run_attempt"`
	Event, Path string
	Base        source `json:"repository"`
	Head        source `json:"head_repository"`
	SHA         string `json:"head_sha"`
	Branch      string `json:"head_branch"`
}

func (r run) approved(repo string) bool {
	if r.Path != workflow.Path || !shaPattern.MatchString(r.SHA) || !strings.EqualFold(r.Base.Name, repo) || !strings.EqualFold(r.Head.Name, repo) {
		return false
	}
	if r.Event == "pull_request" {
		return true
	}
	return r.Event == "schedule" && repo == repository && r.Branch == "main" && r.Base.ID > 0 && r.Base.ID == r.Head.ID
}

type job struct {
	Labels []string
	Status string
	SHA    string `json:"head_sha"`
}

// A different label makes the job ineligible on this runner. A job that could
// match both lanes or either runner's generic labels must block registration.
func (j job) lane() (string, error) {
	var lane string
	ambiguous := false
	for _, label := range j.Labels {
		switch label = strings.ToLower(label); label {
		case "self-hosted", "linux", "x64":
		case ciLane, sonarLane:
			ambiguous = ambiguous || (lane != "" && lane != label)
			lane = label
		default:
			return "", nil
		}
	}
	if lane == "" || ambiguous {
		return "", errors.New("queued job has ambiguous runner labels")
	}
	return lane, nil
}

type pending struct{ sha, lane, event string }

func (m manager) jobs(r run) ([]pending, error) {
	var page struct {
		Total *int `json:"total_count"`
		Jobs  []job
	}
	if r.ID < 1 || r.Attempt < 1 {
		return nil, errors.New("invalid run identity")
	}
	url := fmt.Sprintf("/actions/runs/%d/attempts/%d/jobs?per_page=100", r.ID, r.Attempt)
	if err := m.get(url, &page); err != nil {
		return nil, err
	}
	if page.Total == nil || page.Jobs == nil || *page.Total != len(page.Jobs) {
		return nil, errors.New("incomplete job list")
	}
	var result []pending
	for _, j := range page.Jobs {
		if j.Status != "queued" {
			continue
		}
		lane, err := j.lane()
		if err != nil {
			return nil, err
		}
		if lane == "" {
			continue
		}
		if m.mode == "smoke" || !r.approved(m.repo) || j.SHA != r.SHA {
			return nil, errors.New("unexpected queued runner job")
		}
		result = append(result, pending{r.SHA, lane, r.Event})
	}
	return result, nil
}

func (m manager) queue() ([]pending, error) {
	var all []pending
	for _, state := range []string{"queued", "in_progress"} {
		var page struct {
			Total *int  `json:"total_count"`
			Runs  []run `json:"workflow_runs"`
		}
		if err := m.get("/actions/runs?status="+state+"&per_page=100", &page); err != nil {
			return nil, err
		}
		if page.Total == nil || page.Runs == nil || *page.Total != len(page.Runs) {
			return nil, errors.New("incomplete workflow list")
		}
		for _, r := range page.Runs {
			jobs, err := m.jobs(r)
			if err != nil {
				return nil, err
			}
			all = append(all, jobs...)
		}
	}
	return all, nil
}

func (m manager) pullHeads() (map[string]bool, error) {
	var pulls []struct {
		Head struct {
			SHA  string
			Repo source
		}
	}
	if err := m.get("/pulls?state=open&base=main&per_page=100", &pulls); err != nil {
		return nil, err
	}
	heads := map[string]bool{}
	for _, pr := range pulls {
		if strings.EqualFold(pr.Head.Repo.Name, m.repo) {
			heads[pr.Head.SHA] = true
		}
	}
	return heads, nil
}

func (m manager) mainHead() (string, error) {
	var ref struct {
		Ref    string
		Object struct{ Type, SHA string }
	}
	if err := m.get("/git/ref/heads/main", &ref); err != nil {
		return "", err
	}
	if ref.Ref != "refs/heads/main" || ref.Object.Type != "commit" || !shaPattern.MatchString(ref.Object.SHA) {
		return "", errors.New("cannot verify current main")
	}
	return ref.Object.SHA, nil
}

func (m manager) verifyQueue(jobs []pending) (map[string]bool, error) {
	var pulls map[string]bool
	var current string
	var err error
	if slices.ContainsFunc(jobs, func(j pending) bool { return j.event == "pull_request" }) {
		pulls, err = m.pullHeads()
		if err != nil {
			return nil, err
		}
	}
	if slices.ContainsFunc(jobs, func(j pending) bool { return j.event == "schedule" }) {
		current, err = m.mainHead()
		if err != nil {
			return nil, err
		}
	}
	return m.validateHeads(jobs, pulls, current)
}

func (m manager) validateHeads(jobs []pending, pulls map[string]bool, current string) (map[string]bool, error) {
	held, verified := map[string]bool{}, map[string]bool{}
	for _, j := range jobs {
		if j.event == "pull_request" && !pulls[j.sha] {
			return nil, errors.New("queued revision is no longer an open same-repository PR")
		}
		if j.event == "schedule" && j.sha != current {
			// GitHub may pick any waiting job on this lane, even a stale schedule.
			held[j.lane] = true
			continue
		}
		if verified[j.sha] {
			continue
		}
		var body workflow.Content
		if err := m.get("/contents/"+workflow.Path+"?ref="+j.sha, &body); err != nil {
			return nil, err
		}
		if err := workflow.Verify(body, m.pin); err != nil {
			return nil, err
		}
		verified[j.sha] = true
	}
	return held, nil
}

func (m manager) queuedLane(preferred string) (string, error) {
	jobs, err := m.queue()
	if err != nil {
		return "", err
	}
	held, err := m.verifyQueue(jobs)
	if err != nil {
		return "", err
	}
	for _, j := range jobs {
		if !held[j.lane] && (preferred == "" || j.lane == preferred) {
			return j.lane, nil
		}
	}
	return "", nil
}
