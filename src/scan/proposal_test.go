package scan

import (
	"strings"
	"testing"
)

const triageBody = "## Triage proposal\n\x60\x60\x60json\n" +
	`{"type":"enhancement","complexity":"medium","repo_action":"modify_existing","target_repo":"org/demo","scope":"update report","files_touched":[],"risks":[],"test_plan":["verify"]}` +
	"\n\x60\x60\x60\n" + bot

func TestTriageDraftValidation(t *testing.T) {
	quoted := strings.Replace(triageBody, "proposal\n", "proposal (revised, attempt 5)\nEach ends with `"+bot+"`.\n", 1)
	if !proposal(quoted, 1) || proposal(strings.Replace(quoted, "`"+bot+"`", bot, 1), 1) {
		t.Fatal("quoted marker handling")
	}
	for _, title := range []string{"", " (revision 1)", " (revision 2 — replaces comment 123)", " (revised, attempt 5)", " — #1"} {
		body := strings.Replace(triageBody, "proposal", "proposal"+title, 1)
		if err := verifyTriage("1", strings.NewReader(strings.ReplaceAll(body, "\n", "\r\n"))); err != nil {
			t.Fatal(title, err)
		}
	}
	for _, bad := range []string{
		strings.Replace(triageBody, "proposal", "proposal (revised, attempt 5) #10", 1),
		strings.Replace(triageBody, "proposal", "proposal (revision 1 — #2)", 1),
		strings.Replace(triageBody, "proposal", "proposal rejected", 1),
		strings.Replace(triageBody, "scope", "other", 1),
		strings.Replace(triageBody, "[]", "false", 1),
		strings.Replace(triageBody, bot, "\x60\x60\x60json\n{}\n\x60\x60\x60\n"+bot, 1),
		strings.TrimSuffix(triageBody, bot), triageBody + bot,
	} {
		if verifyTriage("1", strings.NewReader(bad)) == nil {
			t.Fatal("accepted invalid report", bad)
		}
	}
	t.Setenv("FACTORY_STAGE_WORKER", "1")
	if err := Run(setup(t).cfg, []string{"--verify-triage", "01"}); err == nil || err.Error() != "invalid issue number" {
		t.Fatal(err)
	}
}

func approvalRun(t *testing.T, stage string, locked bool) *fixture {
	t.Helper()
	f := codingHandoff(t)
	label := awaiting
	if stage == "spec" {
		label = specApproval
	}
	f.labels(label)
	if locked {
		f.labels(label, working+stage)
	}
	r := f.ledger[key]
	r["stage"], r["phase"], r["lock"] = stage, stage+inFlight, working+stage
	r["revise_stage"], r["revise_signal_id"], r["revise_attempt"] = stage, 2, 2
	r[stage+"_attempt"], r["run_started_at"] = 6, at(3)
	f.comments = []row{post(author, 1, triageBody), post(author, 2, "revise "+stage+": update tests")}
	return f
}

func TestRevisionWithAttemptHeadingCompletesOnce(t *testing.T) {
	for _, locked := range []bool{false, true} {
		f := approvalRun(t, "triage", locked)
		body := strings.Replace(triageBody, "proposal", "proposal (revised, attempt 6)", 1)
		f.comments = append(f.comments, post(author, 4, body))
		if locked {
			f.plan("collect-triage")
			f.labels(awaiting)
		}
		f.plan(none)
		f.plan(none)
		r := f.ledger[key]
		if r["revise_consumed"] != true || r["lock"] != nil || r["phase"] != awaitTriage || r["triage_attempt"] != 6 {
			t.Fatal(r)
		}
		f.comments = append(f.comments, post(author, 5, "approve"))
		f.plan(toSpec)
	}
}

func TestUnrecognizedDeliveryRequiresCorrection(t *testing.T) {
	for _, stage := range []string{"triage", "spec"} {
		for _, locked := range []bool{false, true} {
			f := approvalRun(t, stage, locked)
			f.comments = append(f.comments, post(author, 4, "malformed\n"+bot))
			if f.makeIssue().plan(true) == nil || f.called("issue edit") {
				t.Fatal("unsafe revalidation")
			}
			i := f.plan("blocked")
			if i.entry["revise_consumed"] == true || !f.called("--add-label "+escalated) || len(f.work) != 0 {
				t.Fatal(i.entry, f.calls)
			}
			f.labels(i.labels...)
			f.events = []row{labeled(author, 5, escalated)}
			f.plan(none)
			f.comments = append(f.comments, post(author, 6, "rerun "+stage+": correct the format"))
			f.plan("rerun-" + stage)
		}
	}
}

func TestUnverifiedReportPreservesRetryAndLiveLocks(t *testing.T) {
	f := approvalRun(t, "triage", true)
	f.comments = append(f.comments, post("outside", 4, "invalid\n"+bot))
	f.plan("empty-triage->respawn")
	f.comments = append(f.comments, post(author, 5, "invalid\n"+bot))
	if _, err := f.revalidate(f.work[0]); err == nil {
		t.Fatal("late delivery ignored")
	}
	for _, state := range []string{unknown, alive} {
		f.probe = func(int) string { return state }
		f.plan(none)
	}
	if f.called("issue edit") {
		t.Fatal(f.calls)
	}
}

func TestMissingMarkerAndStaleApproval(t *testing.T) {
	for _, stage := range []string{"triage", "spec"} {
		f := approvalRun(t, stage, false)
		body := triageBody
		if stage == "spec" {
			body = spec
		}
		f.comments = append(f.comments, post(author, 4, strings.TrimSuffix(body, bot)))
		f.plan("blocked")
	}
	f := approvalRun(t, "triage", false)
	f.comments = append(f.comments, post(author, 4, "approve"))
	f.plan(none)
}
