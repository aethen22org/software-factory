#!/usr/bin/env python3
"""#23 adversary F4: a review tick reads the comments endpoint exactly ONCE.

`open_threads()` (count) and `thread_ids()` (ids) used to GET
`repos/<repo>/pulls/<pr>/comments` separately inside `_review_gate()`, so a review item cost 4
gh reads where the spec budgeted 3, and the two reads could disagree if a comment landed between
them (the ids read failing silently gave `ids = []`, which meant `finding_rounds` never advanced
and the same recheck re-spawned forever).

`thread_report()` is now the single read: it returns the thread ids, and `len(ids)` IS the
open-thread count. The wrappers fold from it. The transport itself stays fail-closed (#20/#22):
non-ok, non-list and empty-stdout reads never report zero threads, and an unattributable payload
entry becomes a synthetic key so the count stays non-zero and the round budget still escalates.
No network, and no GraphQL fields are faked.

Also pins #23 F3: `factory:review-recheck` is not a phase label, so the recheck stage is visible
only through its lock, and SKILL.md / control-plane.md / HOWTO.md say so.
"""
import importlib.util
import os
import tempfile
import unittest

from tests.test_worker_lifecycle import CFG, REPO

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("factory_scan",
                                              os.path.join(ROOT, "scripts", "factory-scan.py"))
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)

CFG_R = {**CFG, "max_review_turns": 3,
         "working_labels": {"review": "factory:working-review",
                            "review-recheck": "factory:working-review-recheck"}}
BRANCH = "factory-software-factory-1"
REVIEW_LABELS = ["bugfix", "factory:review"]
REVIEW_RUN = {"phase": "review", "branch": BRANCH, "pr": 7, "review_attempt": 1,
              "adversary_attempt": 1, "run_started_at": "2020-01-01T00:00:00Z"}
FINDING_READ = [{"id": 101, "in_reply_to_id": None, "path": "scripts/factory-scan.py",
                 "line": 12, "body": "finding"},
                {"id": 102, "in_reply_to_id": 101, "body": "rebuttal"},
                {"id": 103, "in_reply_to_id": None, "path": "scripts/factory-scan.py",
                 "line": 40, "body": "second finding"}]


class ThreadFoldTest(unittest.TestCase):
    """One comments read per review tick, ids and count from the same fold."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="factory-thread-fold-")
        scan.REPO_ROOT = self.tmp
        scan.STATE = os.path.join(self.tmp, "state")
        scan.RUNS = os.path.join(self.tmp, "runs")
        scan.PROGRESS = os.path.join(self.tmp, "progress.jsonl")
        self.orig = {}
        for name in ("REPO_ROOT", "STATE", "RUNS", "PROGRESS", "run", "log_progress",
                     "add_label", "_escalate_label", "_post_comment"):
            self.orig[name] = getattr(scan, name)
        self.calls, self.logs, self.label_adds = [], [], []
        scan.log_progress = lambda ev: self.logs.append(ev)

        def fake_add_label(repo, num, label):
            self.label_adds.append(label)
            return True, ""

        scan.add_label = fake_add_label
        scan._escalate_label = lambda *a, **k: None
        scan._post_comment = lambda *a, **k: None

    def tearDown(self):
        for name, value in self.orig.items():
            setattr(scan, name, value)

    def stub(self, thread_read, prs=None, mergeable=("MERGEABLE", "CLEAN")):
        """Fake gh: records every call, answers the endpoint branches real gh would."""
        def fake_run(args, timeout=60):
            joined = " ".join(args)
            self.calls.append(joined)
            if "api" in joined and "/pulls/" in joined and "/comments" in joined:
                return thread_read
            if "/pulls/7/reviews" in joined:
                return True, [{"submitted_at": "2020-01-01T00:00:00Z", "state": "COMMENTED",
                               "body": "Factory findings:\n" + scan.BOT_MARKER}]
            if "pr list" in joined:
                return True, (prs if prs is not None else
                              [{"number": 7, "headRefName": BRANCH, "state": "OPEN"}])
            if "pr view" in joined and "mergeable" in joined:
                return True, {"mergeable": mergeable[0], "mergeStateStatus": mergeable[1]}
            return True, []
        scan.run = fake_run
        return fake_run

    def comments_reads(self):
        return [c for c in self.calls if "/pulls/" in c and "/comments" in c]

    # --- F4: the fold ---------------------------------------------------------------
    def test_review_tick_reads_the_comments_endpoint_once(self):
        self.stub((True, FINDING_READ))
        entry = dict(REVIEW_RUN)
        action, stage, ids = scan._review_gate(CFG_R, REPO, 1, REVIEW_LABELS, entry, "review")
        self.assertEqual(action, "adversary-delivered->recheck-review")
        self.assertEqual(stage, "review-recheck")
        self.assertEqual(ids, [101, 103])          # replies fold into their parent thread
        self.assertEqual(len(self.comments_reads()), 1, self.calls)
        # The recheck path costs TWO reads with a ledger PR: comments + reviews.
        # Mergeability is read only on the ready path, so a recheck never pays for it.
        self.assertEqual(len(self.calls), 2, self.calls)

    def test_wrappers_fold_from_the_same_report(self):
        self.stub((True, FINDING_READ))
        ok, ids = scan.thread_report(CFG_R, REPO, 7)
        cok, count = scan.open_threads(CFG_R, REPO, 7)
        iok, ids2 = scan.thread_ids(CFG_R, REPO, 7)
        self.assertTrue(ok and cok and iok)
        self.assertEqual(count, len(ids))          # count IS len(ids), one per thread
        self.assertEqual(ids, ids2)
        self.assertEqual(count, 2)

    def test_ready_path_costs_three_reads_and_labels_once(self):
        """ONE comments read, reviews, mergeability (#23 C4 budget of 3, F4 fold)."""
        self.stub((True, [{"id": 102, "in_reply_to_id": 101, "body": "rebuttal"}]))
        entry = dict(REVIEW_RUN)
        action, stage, ids = scan._review_gate(CFG_R, REPO, 1, REVIEW_LABELS, entry, "review")
        self.assertEqual(action, "none")
        self.assertIsNone(stage)
        self.assertEqual(ids, [])
        self.assertEqual(len(self.comments_reads()), 1, self.calls)
        self.assertEqual(len(self.calls), 3, self.calls)
        self.assertEqual(self.label_adds, ["factory:ready-to-merge"])
        # single-writer guard (#23 F6): an item already labelled is never re-added
        self.label_adds, self.calls = [], []
        scan._review_gate(CFG_R, REPO, 1, REVIEW_LABELS + ["factory:ready-to-merge"],
                          entry, "review")
        self.assertEqual(self.label_adds, [])
        self.assertEqual(len(self.comments_reads()), 1, self.calls)

    # --- F4: fail-closed transport --------------------------------------------------
    def test_thread_report_fail_closed_never_reads_zero_threads(self):
        for payload in ((False, "gh: HTTP 500"), (True, None), (True, "not json at all")):
            self.stub(payload)
            ok, res = scan.thread_report(CFG_R, REPO, 7)
            self.assertFalse(ok, f"{payload} must fail closed, got {res}")
            self.assertNotEqual(res, [], f"{payload} must never read as zero threads")

    def test_unattributable_entries_count_as_threads_not_zero(self):
        # A top-level comment with no id gets a synthetic key: the count stays non-zero and the
        # per-thread round budget still advances (#23 F4).
        self.stub((True, [{"path": "scripts/factory-scan.py", "line": 12, "body": "finding"}]))
        ok, ids = scan.thread_report(CFG_R, REPO, 7)
        self.assertTrue(ok)
        self.assertEqual(ids, ["unattributed-0"])
        self.assertEqual(scan.open_threads(CFG_R, REPO, 7), (True, 1))   # over-count, never 0
        # A non-dict page is an over-count too.
        self.stub((True, ["bare-object-page"]))
        self.assertEqual(scan.open_threads(CFG_R, REPO, 7), (True, 1))

    def test_gate_reports_unreadable_threads_and_labels_nothing(self):
        self.stub((False, "gh: HTTP 500"))
        entry = {"phase": "review", "branch": BRANCH, "review_attempt": 1,
                 "adversary_attempt": 1}
        action, stage, ids = scan._review_gate(CFG_R, REPO, 1, REVIEW_LABELS, entry, "review")
        self.assertEqual((action, stage, ids), ("none", None, None))
        self.assertEqual(self.label_adds, [])
        fails = [l for l in self.logs if l.get("kind") == "ready-check"]
        self.assertEqual([l["status"] for l in fails], ["fail"])

    def test_unattributable_thread_cannot_recheck_forever(self):
        """The synthetic key keeps finding_rounds advancing, so a payload we cannot attribute
        escalates at max_review_turns instead of re-spawning with ids=[] (#23 F4)."""
        self.stub((True, [{}]))               # top-level comment with no id
        led = {**REVIEW_RUN, "finding_rounds": {}}
        for _ in range(3):
            action, stage, ids = scan._review_gate(CFG_R, REPO, 1, REVIEW_LABELS, led, "review")
            self.assertEqual(action, "adversary-delivered->recheck-review")
            led["finding_rounds"] = scan.bump_finding_rounds(led, ids)
        action, stage, ids = scan._review_gate(CFG_R, REPO, 1, REVIEW_LABELS, led, "review")
        self.assertEqual(action, "review-turns->escalated")
        self.assertIsNone(stage)
        self.assertEqual(scan.over_budget({"finding_rounds": {"unattributed-0": 3}},
                                          ["unattributed-0"], 3), ["unattributed-0"])

    # --- F3: the recheck stage lives only via its lock ----------------------------
    def test_no_review_recheck_phase_label_in_code(self):
        self.assertFalse(hasattr(scan, "REVIEW_RECHECK"))
        # Nothing writes the label, so alone it carries no state at all.
        self.assertEqual(scan.phase_from_labels(["factory:review-recheck"]), "untracked")
        # With the real phase label present the item reads as review.
        self.assertEqual(scan.phase_from_labels(["factory:review-recheck", "factory:review"]),
                         "review")
        self.assertEqual(scan.phase_from_labels(["factory:working-review-recheck"]),
                         "review-recheck-in-flight")
        self.assertEqual(scan.stage_from_phase("review-recheck-in-flight"), "review-recheck")

    def test_docs_record_the_f3_route(self):
        """SKILL.md, control-plane.md and HOWTO.md must state the lock-only route, so the doc
        and the code agree (#23 F3)."""
        for rel in ("skills/software-factory/SKILL.md",
                    "skills/software-factory/references/control-plane.md",
                    "docs/HOWTO.md"):
            text = open(os.path.join(ROOT, rel), encoding="utf-8").read()
            self.assertIn("#23 F3", text, rel)
            self.assertIn("factory:working-review-recheck", text, rel)


if __name__ == "__main__":
    unittest.main()
