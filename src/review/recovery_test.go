package review

import (
	"errors"
	"slices"
	"testing"
	"time"
)

const dispatchRoute = qualityAPI + "/runs?branch=main&event=workflow_dispatch&per_page=1"

func TestMainRecovery(t *testing.T) {
	f := setup(t)
	f.cfg.State = t.TempDir()
	f.row["created_at"] = oldTime
	calls, writes := 0, 0
	gh := func(args ...string) ([]byte, error) {
		calls++
		if slices.Equal(args, []string{"api", "--method", "POST", qualityAPI + "/dispatches", "-f", "ref=main"}) {
			writes++
			if writes == 1 {
				return nil, errors.New("access denied")
			}
			return nil, nil
		}
		return f.gh(args...)
	}
	if ensureMainCI(f.cfg, gh, now.Add(-46*time.Minute)) != nil || calls != 0 {
		t.Fatal("checked before the grace period")
	}
	if ensureMainCI(f.cfg, gh, now) == nil || writes != 1 {
		t.Fatal("missing failed dispatch")
	}
	if ensureMainCI(f.cfg, gh, now) != nil || writes != 2 {
		t.Fatal("failed dispatch not retried")
	}
	before := calls
	if ensureMainCI(f.cfg, gh, now) != nil || calls != before {
		t.Fatal("duplicate daily check")
	}
	f.cfg.State = t.TempDir()
	f.cfg.CIRepositories[factoryRepo] = other
	if ensureMainCI(f.cfg, gh, now) == nil || writes != 2 {
		t.Fatal("untrusted caller dispatched")
	}
	if EnsureMainCI(f.cfg) != nil {
		t.Fatal("uninstalled CLI")
	}
}

func TestDispatchEvidence(t *testing.T) {
	f := setup(t)
	f.cfg.State = t.TempDir()
	f.data[dispatchRoute] = obj{"total_count": 1, "workflow_runs": []obj{f.row}}
	f.data[runsRoute] = obj{"total_count": 0, "workflow_runs": []obj{}}
	f.row["event"] = "workflow_dispatch"
	if r := mainCI(f.cfg, f.gh, now); r.Status != "passed" || r.Event != "workflow_dispatch" {
		t.Fatal(r)
	}
	if err := ensureMainCI(f.cfg, f.gh, now); err != nil {
		t.Fatal(err)
	}
	f.row["event"] = "pull_request"
	if ensureMainCI(f.cfg, f.gh, now.AddDate(0, 0, 1)) == nil {
		t.Fatal("unverified history")
	}
	f.row["event"] = "workflow_dispatch"
	f.row["head_sha"] = other
	if r := mainCI(f.cfg, f.gh, now); !r.missing() {
		t.Fatal(r)
	}
	f.row["head_sha"] = head
	f.data[runsRoute] = obj{"total_count": 1, "workflow_runs": []obj{{"id": 124, "run_attempt": 1, "head_sha": head, "head_branch": "main", "repository": f.row["repository"], "head_repository": f.row["repository"], "path": f.row["path"], "event": "schedule", "created_at": nowTime, "status": "in_progress"}}}
	if r := mainCI(f.cfg, f.gh, now); r.Status != "pending" || r.Event != "schedule" {
		t.Fatal(r)
	}
}
