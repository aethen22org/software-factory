"""#62: pause repeated operator prerequisites, never ordinary unresolved code."""
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from tests import SESSION_FOOTER
from tests.test_factory_scan_merge import HEAD, OPEN, SHA
from tests.test_verdict_contract import AFTER, BEFORE, STARTED, report, scan
from tests.test_worker_lifecycle import CFG, KEY, REPO, issue_item, offline_skills


CONFIG = {**CFG, "rerun_prefix": "factory: rerun", "approve_labels": {"merge": scan.APPROVE_MERGE},
          "keep_labels": [scan.ESCALATED]}
LOCK = "factory:working-adversary"
BLOCKER = "Factory blocker: QUALITY53 provision scanners (measured in attempt 1)"
RERUN_AT = "2020-01-01T12:05:00Z"


def review(attempt, *lines, stage="adversary", **overrides):
    row = report(created=AFTER)
    row.update(commit_id=HEAD, body="\n".join([
        f"Factory {stage}: N={HEAD}", f"Attempt {attempt}: PR #7", "Factory findings:",
        *(lines or [BLOCKER]), scan.BOT_MARKER]))
    return {**row, **overrides}


class BlockerTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        offline_skills(self, scan, tmp)
        out = Path(tmp, "worker.out")
        out.write_text(SESSION_FOOTER, encoding="utf-8")
        self.entry = dict(stage="adversary", phase="adversary-in-flight", lock=LOCK, pr=7,
                          pid=101, pid_state=scan.PROBE_DEAD, run_out=str(out), run_started_at=STARTED,
                          branch=OPEN["headRefName"], spawn_head=HEAD, adversary_attempt=1)
        self.led = {KEY: self.entry}
        self.labels = [scan.REVIEW_LABEL, LOCK]
        self.rows, self.commands, self.logs, self.writes, self.reads = [], [], [], [], []
        self.issue_events, self.inline = [], []
        self.unreadable = self.refused = None
        self.probe = Mock(return_value=(scan.PROBE_DEAD, "exited"))
        self.launch = self.enterContext(patch.object(scan.subprocess, "Popen"))
        self.launch.return_value.pid = 202
        self.enterContext(patch.multiple(
            scan, STATE=tmp, RUNS=tmp, run=self.gh, probe_pid=self.probe, _LIVENESS_CHANGED=[],
            _remote_head=lambda *a: HEAD, latest_owner_comment=lambda *a, **k: "",
            ensure_worker_worktree=lambda *a: (True, ""), utc_now=lambda: RERUN_AT,
            log_progress=lambda event, **k: self.logs.append(event)))

    def gh(self, args, timeout=60):
        if args[:3] == ["gh", "issue", "edit"]:
            op, label = args[-2:]
            self.writes.append((op, label))
            if self.refused == label:
                return False, "write refused"
            if op == "--add-label":
                if label not in self.labels:
                    self.labels.append(label)
            else:
                self.assertEqual(op, "--remove-label")
                self.labels.remove(label)
            return True, ""
        if args[:3] == ["gh", "pr", "view"]:
            return True, OPEN
        self.assertEqual(args[:3], ["gh", "api", "--paginate"])
        path = args[3].removeprefix(f"repos/{REPO}/")
        self.reads.append(path)
        if path == self.unreadable:
            return False, "read unavailable"
        return True, {"issues": [issue_item(1, self.labels)], "issues/1/comments": self.commands,
                      "issues/1/events": self.issue_events, "pulls/7/reviews": self.rows,
                      "pulls/7/comments": self.inline}[path]

    def events(self, kind):
        return [e for e in self.logs if e["kind"] == kind]

    def tick(self):
        return scan.scan_issues(CONFIG, [REPO], self.led)

    def attempt(self, number, *lines, stage="adversary"):
        lock = f"factory:working-{stage}"
        self.labels = [scan.REVIEW_LABEL, lock]
        self.entry.update(stage=stage, phase=stage + "-in-flight", lock=lock,
                          spawn_head="" if stage == "review" else HEAD, **{stage + "_attempt": number})
        self.rows.append(review(number, *lines, stage=stage))
        return self.tick()

    def pause(self):
        self.attempt(1)
        self.assertEqual(self.attempt(2), ([f"{KEY} adversary blocked"], []))

    def test_two_attempts_pause_once_then_idle_even_without_history(self):
        first = self.attempt(1)
        self.assertEqual(first[0], [f"{KEY} adversary-in-flight empty-adversary->respawn"])
        self.assertEqual(first[1][0]["action"], "empty-adversary->respawn")
        self.assertEqual(self.entry["blocker_ids"], ["QUALITY53"])
        self.assertEqual(self.entry["blocker_stage"], "adversary")
        self.assertIn("blocker:QUALITY53", self.entry["run_actions"])
        self.assertEqual(self.reads.count("pulls/7/reviews"), 1)
        self.assertEqual(self.reads.count("pulls/7/comments"), 1)
        self.assertEqual(self.tick(), first)  # a refused spawn cannot count as a second attempt
        self.assertEqual(self.writes, [])
        before = scan._revision_state(self.led)
        self.assertEqual(self.attempt(2), ([f"{KEY} adversary blocked"], []))
        self.assertNotEqual(before, scan._revision_state(self.led))
        self.assertEqual(self.writes, [("--add-label", scan.ESCALATED), ("--remove-label", LOCK)])
        self.assertEqual(self.entry["phase"], "escalated")
        self.assertIsNone(self.entry["lock"])
        self.assertEqual([e["attempt"] for e in self.events("blocker")], [1, 2])
        for event in self.events("blocker"):
            self.assertEqual((event["item"], event["stage"], event["status"]), (KEY, "adversary", "blocked"))
            self.assertEqual(event["blocker_ids"], ["QUALITY53"])
            self.assertEqual(event["note"].count("provision scanners"), 1)
        escalation, = self.events("escalated")
        self.assertEqual((escalation["status"], escalation["worker"], escalation["attempt"]),
                         ("escalated", "none", 2))
        self.assertEqual(self.tick(), ([f"{KEY} escalated none"], []))
        self.led.clear()
        streams = []
        with patch.multiple(scan, resolve_locations=lambda: (CONFIG, {}), load_ledger=lambda: self.led,
                            repo_list=lambda cfg: ([REPO], []), scan_projects=lambda *a: ([], []),
                            closed_issue_numbers=lambda *a: {}):
            for _ in range(2):
                with redirect_stdout(io.StringIO()) as output:
                    scan.main()
                streams.append(output.getvalue())
        self.assertEqual(streams, ["\n".join(sorted(["REPOS 1", KEY + " escalated none"])) + "\n"] * 2)
        self.launch.assert_not_called()

    def test_changed_set_is_a_retry_and_order_or_wording_is_not_a_change(self):
        self.attempt(1)
        other = "Factory blocker: ACCESS provide workflow scope"
        _, work = self.attempt(2, BLOCKER, other, other)
        self.assertEqual(work[0]["action"], "empty-adversary->respawn")
        self.assertEqual(self.entry["blocker_ids"], ["ACCESS", "QUALITY53"])
        self.assertEqual(self.events("blocker")[-1]["note"].count("provide workflow scope"), 1)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.attempt(3, other, BLOCKER + " again"), ([f"{KEY} adversary blocked"], []))

    def test_respawn_preserves_history_and_collects_the_right_actions(self):
        item, = self.attempt(1)[1]
        ok, msg = scan.spawn_stage_worker(CONFIG, item, self.led)
        self.assertTrue(ok, msg)
        self.assertEqual(self.entry["adversary_attempt"], 2)
        self.assertEqual(self.events("worker-summary")[0]["actions"].count("blocker:QUALITY53"), 1)
        Path(self.entry["run_out"]).write_text(SESSION_FOOTER, encoding="utf-8")
        self.rows.append(review(2, submitted_at=RERUN_AT))
        self.assertEqual(self.tick(), ([f"{KEY} adversary blocked"], []))
        self.launch.assert_called_once()

    def test_stages_do_not_share_sets_and_review_has_no_spawn_head(self):
        self.attempt(1)
        for i, stage in enumerate(("review", "review-recheck"), 2):
            _, work = self.attempt(i, stage=stage)
            self.assertEqual(work[0]["action"], f"empty-{stage}->respawn")
            self.assertEqual(self.entry["blocker_stage"], stage)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.attempt(4, stage="review-recheck"), ([f"{KEY} review-recheck blocked"], []))
        self.assertEqual(self.writes[-1], ("--remove-label", "factory:working-review-recheck"))

    def test_deferral_breaks_the_sequence(self):
        self.attempt(1)
        for i, line in ((2, "Factory verdict: QUALITY53 deferred"), (3, BLOCKER)):
            self.assertEqual(self.attempt(i, line)[1][0]["action"], "empty-adversary->respawn")
        self.assertEqual([e["attempt"] for e in self.events("blocker")], [1, 3])
        self.assertEqual(self.writes, [])

    def test_unknown_or_live_candidate_including_final_reprobe_keeps_lock(self):
        self.attempt(1)
        self.entry["windows_pids"] = [102]
        for state in (scan.PROBE_UNKNOWN, scan.PROBE_ALIVE):
            self.probe.side_effect = lambda pid: (state if pid == 102 else scan.PROBE_DEAD, "probe")
            self.assertEqual(self.attempt(2)[1], [])
        self.entry.pop("windows_pids")
        self.probe.side_effect = [(scan.PROBE_DEAD, "exit"), (scan.PROBE_UNKNOWN, "unverified")]
        self.assertEqual(self.tick()[1], [])
        self.assertEqual(self.entry["lock"], LOCK)
        self.assertEqual(self.writes, [])

    def test_missing_evidence_cannot_authorize_escalation(self):
        self.attempt(1)
        for endpoint in ("issues/1/events", "issues/1/comments", "pulls/7/comments", "pulls/7/reviews"):
            with self.subTest(endpoint=endpoint):
                self.logs.clear()
                self.unreadable = endpoint
                lines, work = self.attempt(2)
                self.assertEqual(work, [])
                self.assertEqual(self.writes, [])
                self.assertEqual(self.entry["lock"], LOCK)
                if endpoint.endswith("events"):
                    self.assertIn(f"{KEY} forge-check-unavailable adversary", lines)
                else:
                    self.assertEqual([(e["kind"], e["status"]) for e in self.logs], [("ready-check", "fail")])

    def test_only_selected_current_attempt_can_escalate(self):
        self.attempt(1)
        self.entry["adversary_attempt"] = 2
        for row in (review(1), review(2, commit_id=SHA), review(2, submitted_at=BEFORE),
                    review(2, stage="review"), review(2, user={"login": "other"}),
                    review(2, state="PENDING"), review(2, body=BLOCKER)):
            with self.subTest(row=row):
                self.rows = [row]
                self.tick()
                self.assertEqual(self.writes, [])
        self.rows = [review(2), review(2, "Factory verdict: QUALITY53 withdrawn", "Tool is available.")]
        self.assertEqual(self.tick()[1][0]["action"], "collect-adversary")
        self.assertEqual(self.writes, [])
        self.assertEqual(len(self.events("blocker")), 1)

    def test_malformed_discussion_and_wrong_lock_cannot_escalate(self):
        self.attempt(1)
        self.inline = [None]
        self.assertEqual(self.attempt(2)[1], [])
        self.assertEqual(self.events("ready-check")[-1]["status"], "fail")
        self.inline.clear()
        self.entry.update(stage="review", review_attempt=2)
        self.rows = [review(2, stage="review")]
        self.tick()
        self.assertEqual(self.writes, [])

    def test_blocker_never_proves_receipt_or_cleanup(self):
        row = review(1)
        header = row["body"].splitlines()[:2]
        self.assertFalse(scan._reported_on_pr(dict(OPEN, reviews=[row]), "aethen22", header,
                                              scan._utc(STARTED), scan._utc(AFTER)))
        self.assertIsNone(scan.worker_report(row, "aethen22", 7, HEAD))
        self.rows = [row]
        self.assertFalse(scan.stage_delivered(CONFIG, REPO, 1, "adversary", self.labels, self.entry, strict=True))

    def test_refused_writes_are_retryable_without_an_extra_blocker_event(self):
        self.attempt(1)
        self.refused = scan.ESCALATED
        self.assertEqual(self.attempt(2)[1], [])
        self.assertEqual(self.writes, [("--add-label", scan.ESCALATED)])
        self.refused = LOCK
        self.assertEqual(self.tick()[1], [])
        self.assertEqual(self.entry["lock"], LOCK)
        self.assertEqual(self.events("prune")[-1]["status"], "fail")
        self.refused = None
        self.assertEqual(self.tick(), ([f"{KEY} adversary blocked"], []))
        self.assertEqual(len(self.events("blocker")), 2)
        self.assertEqual(len(self.events("escalated")), 1)

    def rerun(self, signal_id):
        self.commands.append(dict(id=signal_id, user={"login": "Aethen22"}, created_at="2020-01-01T12:04:00Z",
                                  body="factory: rerun adversary"))
        item, = self.tick()[1]
        self.assertEqual(item["action"], "rerun-adversary")
        ok, msg = scan.launch_fresh(CONFIG, item, self.led)
        self.assertTrue(ok, msg)
        self.assertIn(scan.ESCALATED, self.labels)
        self.assertEqual(self.entry["adversary_attempt"], self.entry["rerun_attempt"])
        Path(self.entry["run_out"]).write_text(SESSION_FOOTER, encoding="utf-8")

    def test_only_proven_rerun_clears_pause_and_failed_prune_retries(self):
        self.pause()
        self.rerun(41)
        self.assertEqual(self.entry["adversary_attempt"], 3)
        self.labels.remove(LOCK)  # successful workers normally release their own lock
        self.unreadable = "pulls/7/reviews"
        self.assertEqual(self.tick()[1], [])
        self.unreadable = None
        self.assertEqual(self.tick()[1], [])  # no new report yet
        self.assertIn(scan.ESCALATED, self.labels)
        self.rows.append(review(3, "Factory verdict: QUALITY53 withdrawn", "Scanner is available.",
                                submitted_at=RERUN_AT))
        self.refused = scan.ESCALATED
        self.assertEqual(self.tick()[1], [])
        self.assertEqual(self.events("prune")[-1]["status"], "fail")
        self.assertIn(scan.ESCALATED, self.labels)
        self.assertEqual(self.entry["phase"], "escalated")
        self.refused = None
        self.assertEqual(self.tick()[1], [])
        self.assertEqual(self.labels, [scan.REVIEW_LABEL])
        self.assertEqual(self.entry["phase"], "review")
        self.launch.assert_called_once()

    def test_rerun_cannot_borrow_coverage_from_a_different_report(self):
        self.pause()
        self.rerun(41)
        self.labels.remove(LOCK)
        self.rows.extend([review(3, "No verdicts", submitted_at=RERUN_AT),
                          review(2, "Factory verdict: QUALITY53 withdrawn", submitted_at=RERUN_AT)])
        self.assertEqual(self.tick()[1], [])
        self.assertIn(scan.ESCALATED, self.labels)

    def test_repeated_blocked_rerun_requires_a_new_command(self):
        self.pause()
        self.rerun(41)
        self.rows.append(review(3, submitted_at=RERUN_AT))
        self.assertEqual(self.tick(), ([f"{KEY} adversary blocked"], []))
        self.assertEqual(self.tick(), ([f"{KEY} escalated none"], []))
        self.rerun(42)
        self.assertEqual(self.entry["adversary_attempt"], 4)

    def test_label_alone_does_not_replay_a_request_from_before_escalation(self):
        self.commands.append(dict(id=41, user={"login": "Aethen22"}, created_at=BEFORE,
                                  body="factory: rerun adversary"))
        self.pause()
        self.led.clear()
        self.issue_events.append(dict(event="labeled", label={"name": scan.ESCALATED}, created_at=AFTER))
        self.assertEqual(self.tick(), ([f"{KEY} escalated none"], []))

    def test_cards_only_log_and_prerequisites_are_sanitized(self):
        card = "project:org/1/card/id"
        led = {card: self.entry}
        for n in (1, 2):
            self.entry["adversary_attempt"] = n
            scan._blocker_action(CONFIG, card, led, "adversary", {"ACCESS": "provision token: private-value"}, None)
        self.assertEqual(self.writes, [])
        self.assertIn("escalation unavailable", self.events("blocker")[-1]["note"])
        self.assertNotIn("private-value", str(self.logs))

    def test_one_verified_template_describes_all_review_stages(self):
        for stage in ("review", "review-recheck", "adversary"):
            roles, template = scan.resolve_worker_skills(CONFIG, stage)
            self.assertEqual(roles[0], "software-factory")
            self.assertIn("Factory blocker: <id> <operator-owned prerequisite>", template)
            self.assertIn("--status blocked", template)
