package scan

import (
	"crypto/sha256"
	"encoding/base64"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/workflow"
)

func ciDelivery(t *testing.T, run row) *fixture {
	t.Helper()
	f := setup(t, reviewLabel)
	f.install("coding")
	f.cfg.CIRepositories = map[string]string{repo: fmt.Sprintf("%x", sha256.Sum256([]byte("workflow")))}
	f.ledger[key] = row{"stage": "coding", "coding_attempt": 1, "pid": 77,
		"review_runs": row{"coding": row{"started": at(1)}}}
	f.comments = []row{post(author, 2, receipt("coding")+"local tests passed\n"+bot)}
	f.pr["mergeStateStatus"] = "UNSTABLE"
	run["id"], run["event"], run["run_attempt"], run["path"], run["head_sha"] = 9, "pull_request", 1, workflow.Path, head
	run["repository"], run["head_repository"] = row{"full_name": repo}, row{"full_name": repo}
	run["pull_requests"] = []row{{"number": prNum}}
	f.github = func(args []string) (any, bool) {
		switch {
		case strings.Contains(args[1], "/actions/runs?"):
			return row{"total_count": 1, "workflow_runs": []row{run}}, true
		case strings.Contains(args[1], "/contents/"):
			return row{"type": "file", "path": workflow.Path, "encoding": "base64", "content": base64.StdEncoding.EncodeToString([]byte("workflow"))}, true
		case strings.Contains(args[1], "/actions/runs/9/attempts/1/jobs?"):
			job := row{"name": "quality / factory-quality", "head_sha": head, "run_id": 9, "status": "completed", "conclusion": run["conclusion"]}
			return row{"total_count": 1, "jobs": []row{job}}, true
		}
		return nil, false
	}
	return f
}

func failedRun() row { return row{"status": "completed", "conclusion": "failure"} }

func TestFailedCIDispatch(t *testing.T) {
	run := failedRun()
	f := ciDelivery(t, run)
	f.plan(fixCI)
	job := f.work[0]
	run["status"] = "queued"
	if f.launch(job) == nil || f.called("--add-label") {
		t.Fatal("repair launched after rerun")
	}
	run["status"] = "completed"
	f.spawn = func(w worker) (int, error) {
		data, err := os.ReadFile(filepath.Clean(w.prompt))
		if err != nil || !strings.Contains(string(data), `"ci_failed_head":"`+head+`"`) || strings.Contains(string(data), verifyHead) {
			t.Fatal(err, string(data))
		}
		return 105, nil
	}
	spawned, merges := f.dispatch()
	entry := f.ledger[key]
	if len(spawned) != 1 || spawned[0]["ok"] != true || len(merges) != 0 || !f.called("--add-label "+working+"coding") ||
		entry["coding_attempt"] != 2 || entry["spawn_head"] != head || entry["pr"] != prNum || entry["ready_head"] != nil {
		t.Fatal(spawned, merges, entry)
	}
	f.plan(none) // old attempt cannot authorize another worker
	entry["lock"], entry["phase"] = nil, "review"
	obj(obj(entry["review_runs"])["coding"])["started"] = at(3)
	f.comments = append(f.comments, post(author, 4, strings.Replace(receipt("coding"), "Attempt 1", "Attempt 2", 1)+"unchanged\n"+bot))
	f.plan(none)
	run["conclusion"] = "success"
	f.plan(toReview)
}

func TestCIRecoveryGuards(t *testing.T) {
	for name, change := range map[string]func(*fixture){
		"alive":          func(f *fixture) { f.probe = func(int) string { return alive } },
		"unknown":        func(f *fixture) { f.probe = func(int) string { return unknown } },
		"uncollected":    func(f *fixture) { f.ledger[key]["lock"] = working + "coding" },
		"merge approval": func(f *fixture) { f.labels(reviewLabel, "factory:approve-merge") },
		"mergeability":   func(f *fixture) { f.pr["mergeable"] = "UNKNOWN" },
		"stale":          func(f *fixture) { f.pr["headRefOid"] = old },
		"wrong worker":   func(f *fixture) { f.comments[0]["user"] = row{"login": "stranger"} },
		"unpinned":       func(f *fixture) { f.cfg.CIRepositories[repo] = strings.Repeat("a", 64) },
	} {
		t.Run(name, func(t *testing.T) {
			f := ciDelivery(t, failedRun())
			change(f)
			f.plan(none)
		})
	}
	f := ciDelivery(t, failedRun())
	f.comments = append(f.comments, post(author, 3, "abort"))
	f.plan("abort")
	f.comments[1] = post(author, 3, "rerun coding: only tests")
	f.plan("rerun-coding")
}
