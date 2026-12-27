"""#39/#43: a finished adversary or reviewer recheck needs its own fresh verdict report."""
import json
import os
import tempfile
import unittest
from tests import SESSION_FOOTER
from unittest.mock import patch

from tests.test_factory_scan_merge import HEAD, OPEN, review_history
from tests.test_worker_lifecycle import CFG, KEY, REPO, issue_item, offline_skills, scan


STAGES = ("adversary", "review-recheck")
START = "2020-01-01T12:00:00"  # naive ledger stamps are UTC
BRANCH = "factory-software-factory-1"
COMMENTS = ["gh", "api", "--paginate", f"repos/{REPO}/pulls/7/comments"]
REVIEWS = ["gh", "api", "--paginate", f"repos/{REPO}/pulls/7/reviews"]
OLD = {"id": 11, "created_at": "2020-01-01T11:59:59Z", "updated_at": "2020-01-01T12:01:00Z"}
REPLY = {"id": 12, "in_reply_to_id": 11, "created_at": "2020-01-01T13:00:01+01:00",
         "user": {"login": "Aethen22"},
         "body": "Factory verdict: 11 withdrawn\n" + scan.BOT_MARKER}


class ReviewDeliveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        offline_skills(self, scan, tmp.name)
        self.footer = os.path.join(tmp.name, "worker.out")
        with open(self.footer, "w", encoding="utf-8") as fh:
            fh.write(SESSION_FOOTER)
        self.calls, self.logs = [], []
        self.prs = True, [{"number": 7, "headRefName": BRANCH, "state": "OPEN"}]
        self.comments = True, []
        self.reviews = True, []
        stubs = patch.multiple(scan, run=self.gh, probe_pid=lambda pid: (scan.PROBE_DEAD, "exited"),
                               log_progress=lambda event, **kw: self.logs.append(event), STATE=tmp.name, RUNS=tmp.name,
                               _LIVENESS_CHANGED=[])
        stubs.start()
        self.addCleanup(stubs.stop)

    def gh(self, args, timeout=60):
        self.calls.append(args)
        if args[:3] == ["gh", "pr", "list"]:
            self.assertEqual(args[args.index("--state") + 1], "all")
            self.assertEqual(args[args.index("--repo") + 1], REPO)
            return self.prs
        if args == COMMENTS:
            return self.comments
        if args == REVIEWS:
            return self.reviews
        if args[:3] == ["gh", "pr", "view"]:
            return True, {"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}
        if f"repos/{REPO}/issues" in args:
            return True, [issue_item(1, self.labels)]
        if f"repos/{REPO}/issues/1/comments" in args:
            return True, [{"body": "Review delivered.\n<!-- factory-bot -->",
                           "created_at": "2020-01-01T12:05:00Z"}]
        self.fail(f"unexpected gh call: {args}")

    def tick(self, stage, action, **overrides):
        self.calls.clear()
        lock = f"factory:working-{stage}"
        self.labels = ["factory:review", lock]
        self.ledger = {KEY: {"stage": stage, "phase": f"{stage}-in-flight", "lock": lock,
                             "pid": 101, "pid_state": scan.PROBE_DEAD, "run_out": self.footer,
                             "review_attempt": 1, "adversary_attempt": 1, f"{stage}_attempt": 1,
                             "run_started_at": START, **overrides}}
        lines, work = scan.scan_issues(CFG, [REPO], self.ledger)
        self.assertEqual(lines, [f"{KEY} {stage}-in-flight {action}"])
        self.assertEqual([item["action"] for item in work], [action])
        return work[0]

    def test_empty_attempt_respawns_same_stage_with_lock(self):
        for stage in STAGES:
            with self.subTest(stage=stage):
                item = self.tick(stage, f"empty-{stage}->respawn")
                self.assertEqual(self.calls.count(COMMENTS), 1)
                with patch.object(scan, "ensure_worker_worktree", return_value=(True, "")), \
                        patch.object(scan, "_remote_head", return_value=HEAD), \
                        patch.object(scan.subprocess, "Popen") as launch:
                    launch.return_value.pid = 202
                    ok, msg = scan.spawn_stage_worker(CFG, item, self.ledger)
                    self.assertTrue(ok, msg)
                    launch.assert_called_once()
                    launch.call_args.kwargs["stdout"].close()
                    self.assertTrue(launch.call_args.kwargs["start_new_session"])
                entry = self.ledger[KEY]
                self.assertEqual(scan.stage_attempt(entry, stage), 2)
                self.assertEqual(entry["review_attempt"], 1)
                self.assertEqual(entry["lock"], f"factory:working-{stage}")

    def test_previous_finding_edited_after_start_is_not_new_delivery(self):
        self.prs = True, [{"number": 8, "headRefName": BRANCH},
                          {"number": 7, "headRefName": "custom", "state": "MERGED"}]
        self.comments = True, [OLD]
        for stage in STAGES:
            self.tick(stage, f"empty-{stage}->respawn", branch="custom")
            lookup, = [c for c in self.calls if c[1:3] == ["pr", "list"]]
            self.assertEqual(lookup[lookup.index("--head") + 1], "custom")
            self.assertEqual(self.calls.count(COMMENTS), 1)

    def test_reply_at_same_instant_as_naive_utc_start_collects(self):
        self.comments = True, [OLD, {**REPLY, "created_at": "2020-01-01T13:00:00+01:00"}]
        for stage in STAGES:
            with self.subTest(stage=stage):
                self.tick(stage, f"collect-{stage}")
                self.assertEqual(self.calls.count(COMMENTS), 1)

    def test_orphan_without_footer_skips_pr_reads(self):
        for stage in STAGES:
            self.tick(stage, f"orphan-{stage}->respawn", run_out="")
            self.assertNotIn(COMMENTS, self.calls)
            self.assertFalse(any(c[1] == "pr" for c in self.calls))

    def test_fresh_comment_or_reply_on_later_page_collects(self):
        for stage in STAGES:
            for payload in ([{"id": 13, "created_at": "2020-01-01T12:00:01Z",
                              "user": {"login": "Aethen22"},
                              "body": "Factory verdict: 13 withdrawn\n" + scan.BOT_MARKER}],
                            json.dumps([OLD]) + "\n" + json.dumps([REPLY])):
                self.comments = True, payload
                self.tick(stage, f"collect-{stage}")
                self.assertEqual(self.calls.count(COMMENTS), 1)

    def test_empty_runs_still_retry_after_many_attempts(self):
        for stage in STAGES:
            spent = {f"{stage}_attempt": 1000}
            self.comments = True, [OLD]
            self.tick(stage, f"empty-{stage}->respawn", **spent)
            self.comments = True, [REPLY]
            self.tick(stage, f"collect-{stage}", **spent)

    def test_missing_or_unreadable_pr_collects_without_requesting_comments(self):
        for result in ((False, "timeout"), (True, {}), (True, []), (True, [None]),
                       (True, [{"headRefName": BRANCH}]), (True, [{"headRefName": "other"}])):
            with self.subTest(prs=result):
                self.prs = result
                self.tick("adversary", "collect-adversary")
                self.assertNotIn(COMMENTS, self.calls)

    def test_unreadable_comments_never_respawn(self):
        for result in ((False, "timeout"), (True, None), (True, {}), (True, "bad json"),
                       (True, '[]\n{}'), (True, [None]), (True, [{"created_at": "bad"}])):
            self.comments = result
            for stage in STAGES:
                with self.subTest(stage=stage, read=result):
                    self.tick(stage, f"collect-{stage}")
                    self.assertEqual(self.calls.count(COMMENTS), 1)

    def test_bad_lower_bound_collects_and_only_logs_future_stamp(self):
        future = "2999-01-01T00:00:00Z"
        for stage in STAGES:
            for stamp in (None, "not a date", future):
                self.logs.clear()
                self.tick(stage, f"collect-{stage}", run_started_at=stamp)
                self.assertNotIn(COMMENTS, self.calls)
                if stamp == future:
                    self.assertEqual([e["kind"] for e in self.logs], ["stamp-anomaly"])
                    self.assertEqual(self.logs[0]["run_started_at"], future)
                    self.assertEqual(self.logs[0]["stage"], stage)
                else:
                    self.assertEqual(self.logs, [])

    def test_review_merge_and_rerun_shortcuts_do_not_probe_github(self):
        entry = {"run_started_at": START}
        for stage in ("review", "merge"):
            self.assertTrue(scan.stage_delivered(CFG, REPO, 1, stage, [], entry))
        for stage in STAGES:
            self.assertTrue(scan.rerun_delivered(CFG, REPO, 1, stage, [], entry))
        self.assertEqual(self.calls, [])

    def gate(self):
        entry, receipts, reports = review_history(HEAD, START)
        self.prs, self.reviews = (True, [OPEN]), (True, reports)
        return scan._review_gate(CFG, REPO, 1, ["factory:review"], entry, "review", comments=receipts)

    def test_review_gate_reuses_one_snapshot_even_when_empty(self):
        for rows, ready in (([], False), ([REPLY], True)):
            self.calls.clear()
            self.comments = True, rows
            with patch.object(scan, "add_label", return_value=(True, "")) as add:
                self.gate()
                self.assertEqual(add.called, ready)
            self.assertEqual(self.calls.count(COMMENTS), 1)
            self.assertEqual(self.calls.count(REVIEWS), 1)
            self.assertEqual(len([c for c in self.calls if c[1:3] == ["pr", "list"]]), 1)

    def test_review_gate_rejects_non_array_reply_pages(self):
        for payload in (REPLY, "[]\n" + json.dumps(REPLY)):
            with self.subTest(payload=payload), \
                    patch.object(scan, "add_label", return_value=(True, "")) as add:
                self.calls.clear()
                self.comments = True, payload
                result = self.gate()
                add.assert_not_called()
                self.assertEqual(result, ("none", None, None))
                self.assertEqual(self.calls.count(COMMENTS), 1)

    def test_old_finding_alone_cannot_trigger_adversary_delivered_recheck(self):
        other = {**REPLY, "body": "Factory verdict: F2 withdrawn\n" + scan.BOT_MARKER}
        for rows, action in (([OLD], "none"), ([OLD, other], "adversary-delivered->recheck-review")):
            self.calls.clear()
            self.comments = True, rows
            result = self.gate()
            self.assertEqual(result[0], action)
            self.assertEqual(result[2], [OLD["id"]])
            self.assertEqual(self.calls.count(COMMENTS), 1)
            self.assertEqual(self.calls.count(REVIEWS), 1)

    def test_deferred_verdict_is_not_delivery(self):
        self.reviews = True, [{"state": "COMMENTED", "submitted_at": START,
                               "user": {"login": "Aethen22"},
                               "body": "Factory verdict: F2 deferred\n" + scan.BOT_MARKER}]
        for stage in STAGES:
            self.tick(stage, f"empty-{stage}->respawn")
            self.assertEqual(scan.next_attempt(self.ledger[KEY], stage), 2)
            self.assertEqual(self.ledger[KEY]["lock"], f"factory:working-{stage}")
            self.assertFalse(any(row.get("status") == "ok" for row in self.logs))

    def test_confirmed_rewrite_escalates_instead_of_collecting_or_respawning(self):
        old, new = "a" * 40, "b" * 40
        self.reviews = True, [{"state": "COMMENTED", "submitted_at": START,
                               "user": {"login": "Aethen22"},
                               "body": f"Factory verdict: F10 fixed\nFactory head: {new}\n"
                                       + scan.BOT_MARKER}]
        for stage in STAGES:
            lock = f"factory:working-{stage}"
            self.labels = ["factory:review", lock]
            entry = {"key": KEY, "stage": stage, "pid": 101, "pid_state": scan.PROBE_DEAD,
                     "run_started_at": START, "run_out": self.footer, "branch": BRANCH,
                     "spawn_repo": REPO, "spawn_head": old, "lock": lock}
            with patch.object(scan, "_remote_head", return_value=new), \
                    patch.object(scan, "_descendant", return_value=False), \
                    patch.object(scan, "add_label", return_value=(True, "")) as add, \
                    patch.object(scan, "remove_label", return_value=(True, "")) as remove:
                lines, work = scan.scan_issues(CFG, [REPO], {KEY: entry})
            self.assertEqual(work, [])
            self.assertEqual(lines, [f"{KEY} {stage}-in-flight none"])
            self.assertEqual(entry["phase"], "escalated")
            self.assertEqual(entry["spawn_head"], old)
            add.assert_called_once_with(REPO, "1", scan.ESCALATED)
            remove.assert_called_once_with(REPO, 1, lock)
            self.assertEqual(self.logs[-1]["kind"], "head-rewrite")
            self.assertEqual(self.logs[-1]["status"], "fail")
            item = {"key": KEY, "stage": stage, "action": f"rerun-{stage}"}
            self.assertEqual(scan.spawn_stage_worker(CFG, item, {KEY: entry}),
                             (False, "branch history requires owner review"))


if __name__ == "__main__":
    unittest.main()
