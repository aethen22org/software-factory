package checks

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"software-factory/config"
)

const repo = "org/test"

var head = strings.Repeat("a", 40)

const file = ".github/workflows/quality.yml"
const one = "2020-01-01T10:00:00Z"
const two = "2020-01-01T10:01:00Z"

func post(body string) record {
	return record{"created_at": two, "updated_at": two, "body": body + "\nProof\n<!-- factory-bot -->", "user": record{"login": "bot"}}
}
func delivery() record { return post("Factory coding: N=" + head + "\nAttempt 2: PR #4") }
func entry() record {
	return record{"coding_attempt": 2, "review_runs": record{"coding": record{"started": one, "pr": 4}}}
}
func conf() config.Config {
	return config.Config{CIRepositories: map[string]string{repo: fmt.Sprintf("%x", sha256.Sum256([]byte("workflow")))}, Raw: record{"worker_login": "bot", "quality": record{}}}
}

func TestReceipts(t *testing.T) {
	c := conf()
	if err := Verify(c, Request{repo, 1, 4, head, "coding", entry(), []record{delivery()}}, nil); err != nil {
		t.Fatal(err)
	}
	if err := Verify(config.Config{Raw: record{"gate_owner": "bot"}}, Request{repo, 1, 4, head, "coding", nil, nil}, nil); err != nil {
		t.Fatal(err)
	}
	if Verify(c, Request{repo, 1, 4, "bad", "coding", nil, nil}, nil) == nil {
		t.Fatal()
	}
	for key, value := range (record{"user": nil, "created_at": one, "updated_at": one, "body": "<!-- factory-bot ping -->", "other": true}) {
		row := delivery()
		row[key] = value
		if key == "other" {
			row["user"] = record{"login": "stranger"}
		}
		if Verify(c, Request{repo, 1, 4, head, "coding", entry(), []record{row}}, nil) == nil {
			t.Fatal(key)
		}
	}
	e := entry()
	e["run_out"] = filepath.Join(t.TempDir(), "out")
	if err := os.WriteFile(e["run_out"].(string), nil, 0600); err != nil {
		t.Fatal(err)
	}
	e["stage"] = "coding"
	e["run_attempt"] = 2
	delete(e, "coding_attempt")
	if _, err := receipt(c, 4, head, e, []record{delivery()}, true); err != nil {
		t.Fatal(err)
	}
	e["review_runs"].(record)["review"] = record{"started": one}
	if _, err := receipt(c, 4, head, e, []record{delivery()}, true); err == nil {
		t.Fatal("late")
	}
	if _, err := receipt(c, 5, head, e, nil, true); !errors.Is(err, ErrUnreadable) {
		t.Fatal(err)
	}
	e["coding_attempt"] = 0
	if _, err := receipt(c, 4, head, e, nil, true); !errors.Is(err, ErrUnreadable) {
		t.Fatal(err)
	}
}

func TestCI(t *testing.T) {
	t.Run("success", func(t *testing.T) { checkCI(t, "success", "failure", nil) })
	t.Run("failure", func(t *testing.T) { checkCI(t, "failure", "success", ErrFailed) })
}

func checkCI(t *testing.T, conclusion, opposite string, want error) {
	run := record{"id": 7, "event": "pull_request", "run_attempt": 2, "head_sha": head, "path": file, "repository": record{"full_name": repo}, "head_repository": record{"full_name": repo}, "pull_requests": []record{{"number": 4}}, "status": "completed", "conclusion": conclusion}
	runs := record{"total_count": 1, "workflow_runs": []record{run}}
	content := record{"type": "file", "encoding": "base64", "path": file, "content": base64.StdEncoding.EncodeToString([]byte("workflow"))}
	job := record{"name": "quality / factory-quality", "run_id": 7, "head_sha": head, "run_attempt": 2, "status": "completed", "conclusion": conclusion}
	jobs := record{"total_count": 1, "jobs": []record{job}}
	gh := func(args ...string) ([]byte, error) {
		switch args[1] {
		case "repos/" + repo + "/actions/runs?event=pull_request&head_sha=" + head + "&per_page=100":
			return json.Marshal(runs)
		case "repos/" + repo + "/contents/" + file + "?ref=" + head:
			return json.Marshal(content)
		case "repos/" + repo + "/actions/runs/7/attempts/2/jobs?per_page=100":
			return json.Marshal(jobs)
		}
		t.Fatal(args)
		return nil, nil
	}
	verify := func(gh github) error {
		return Verify(conf(), Request{repo, 1, 4, head, "merge", entry(), []record{delivery()}}, gh)
	}
	if err := verify(gh); !errors.Is(err, want) {
		t.Fatalf("got %v, want %v", err, want)
	}
	if !errors.Is(verify(func(...string) ([]byte, error) { return nil, errors.New("offline") }), ErrUnreadable) {
		t.Fatal()
	}
	for _, change := range []struct {
		row record
		k   string
		v   any
	}{
		{runs, "total_count", 2}, {run, "event", "schedule"}, {run, "path", "other"}, {run, "id", 0},
		{run, "head_sha", "old"}, {run, "head_repository", record{}}, {run, "pull_requests", nil},
		{run, "status", "queued"}, {run, "conclusion", "cancelled"}, {run, "conclusion", opposite},
		{content, "content", "bad"}, {jobs, "total_count", 4}, {job, "run_attempt", 1},
		{job, "status", "queued"}, {job, "head_sha", "old"}, {job, "name", "sonar"}, {job, "run_id", 8},
		{job, "conclusion", "cancelled"}, {job, "conclusion", opposite},
	} {
		old := change.row[change.k]
		change.row[change.k] = change.v
		if err := verify(gh); err == nil || errors.Is(err, ErrFailed) {
			t.Fatalf("untrusted %s=%v returned %v", change.k, change.v, err)
		}
		change.row[change.k] = old
	}
	jobs["total_count"], jobs["jobs"] = 2, []record{job, job}
	if err := verify(gh); err == nil || errors.Is(err, ErrFailed) {
		t.Fatalf("ambiguous aggregate returned %v", err)
	}
	newer := maps.Clone(run)
	newer["id"], newer["status"], newer["conclusion"] = 8, "queued", nil
	runs["total_count"], runs["workflow_runs"] = 2, []record{run, newer}
	if err := verify(gh); !errors.Is(err, ErrWaiting) {
		t.Fatalf("newer pending run returned %v", err)
	}
}

func TestLocal(t *testing.T) {
	c, err := config.Load(filepath.Join("..", "..", "bin", "factory"))
	if err != nil {
		t.Fatal(err)
	}
	c.Raw["worker_login"] = "bot"
	body := "Factory quality: ok N=" + head + "\nFactory head: " + head + "\nLanguages: python\nCoverage: python=88\nTools: bandit=local(0),osv=local(0),pip-audit=local(0),semgrep=local(0),sonar=ci\nExceptions: 0"
	tree := record{"truncated": false, "tree": []record{{"type": "tree", "path": "src"}, {"type": "blob", "path": "src/file.py"}}}
	view := record{"headRefOid": head, "changedFiles": 1, "files": []record{{"path": "src/file.py"}}}
	sonar := record{"name": "sonar", "head_sha": head, "status": "completed", "conclusion": "success"}
	gh := func(args ...string) ([]byte, error) {
		switch {
		case args[0] == "pr":
			return json.Marshal(view)
		case strings.Contains(args[1], "trees/"):
			return json.Marshal(tree)
		case strings.Contains(args[1], "check-runs"):
			return json.Marshal(record{"total_count": 1, "check_runs": []record{sonar}})
		case strings.Contains(args[1], "contents/"):
			row := fmt.Sprintf(`{"id":"id","tool":"bandit","rule":"B1","hash":"%s","path":"p","expires":"%s","reason":"reviewed"}`, strings.Repeat("a", 64), time.Now().UTC().AddDate(1, 0, 0).Format(time.DateOnly))
			registry := "```factory-exceptions\n[" + row + "]\n```"
			return json.Marshal(record{"path": "docs/QUALITY-GATES.md", "encoding": "base64", "content": base64.StdEncoding.EncodeToString([]byte(registry))})
		}
		t.Fatal(args)
		return nil, nil
	}
	verify := func(b string) error {
		return Verify(c, Request{repo, 1, 4, head, "merge", entry(), []record{post(b), delivery()}}, gh)
	}
	if err = verify(body); err != nil {
		t.Fatal(err)
	}
	if err = verify(strings.Replace(body, "Exceptions: 0", "Exceptions: 1", 1)); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{body + "\nCoverage: python=90", strings.Replace(body, "ok", "fail", 1), strings.Replace(body, "88", "70", 1), strings.Replace(body, "Exceptions: 0", "Exceptions: 2", 1), "Factory quality: ok N=" + head} {
		if verify(bad) == nil {
			t.Fatal(bad)
		}
	}
	for _, change := range []struct {
		r record
		k string
		v any
	}{{tree, "truncated", true}, {tree, "tree", []record{{"path": "?"}}}, {view, "headRefOid", "old"}, {view, "changedFiles", 3}, {sonar, "conclusion", "failure"}} {
		old := change.r[change.k]
		change.r[change.k] = change.v
		if verify(body) == nil {
			t.Fatal(change.k)
		}
		change.r[change.k] = old
	}
}
