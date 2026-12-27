"""Compatibility for a current-stage launch missing its review_runs record (#50)."""
import unittest
from unittest.mock import patch

from tests.test_factory_scan_merge import (
    CFG_M, HEAD, KEY, OPEN, REPO, SHA, STAGES, issue_item, receipts, rest_reports, review_entry, scan,
)


def legacy(stage="review", **updates):
    entry = review_entry(stage=stage, pr=7, head=HEAD)
    runs = entry["review_runs"]
    entry["run_started_at"] = runs[stage]["started"]
    for name in STAGES[STAGES.index(stage):]:
        del runs[name]
    return {**entry, **updates}


class ReviewReceiptFolding(unittest.TestCase):
    def test_current_coding_can_recover_without_a_pr_number_at_spawn(self):
        entry = legacy("coding", pr=None, head=None)
        entry["review_runs"]["review"] = review_entry()["review_runs"]["review"]
        self.assertEqual(scan._next_review(CFG_M, entry, OPEN, receipts()), "coding-delivered->review")
        self.assertEqual(entry["review_runs"], {"coding": review_entry()["review_runs"]["coding"]})

    def test_only_verified_current_clock_survives_the_next_launch(self):
        entry = legacy()
        before = scan._revision_state({KEY: entry})
        for record in (entry, review_entry()):
            self.assertEqual(scan._next_review(CFG_M, record, OPEN, receipts()[:2]),
                             "review-delivered->adversary")
        self.assertNotEqual(before, scan._revision_state({KEY: entry}))
        self.assertEqual(entry["review_runs"]["review"], review_entry()["review_runs"]["review"])
        entry.update(stage="adversary", run_started_at=review_entry()["run_started_at"])
        self.assertEqual(scan._next_review(CFG_M, entry, OPEN, receipts()), "")
        self.assertEqual(scan._next_review(CFG_M, entry, dict(OPEN, headRefOid=SHA), receipts()),
                         "coding-delivered->review")

    def test_invalid_fallback_neither_credits_review_nor_replays_coding(self):
        for changes in (dict(review_attempt=0), dict(review_attempt=2), dict(pr=9), dict(head=SHA),
                        dict(spawn_head=SHA), dict(run_started_at="bad"),
                        dict(run_started_at="2026-12-24T08:01:31Z")):
            with self.subTest(changes=changes):
                entry = legacy(**changes)
                self.assertEqual(scan._next_review(CFG_M, entry, OPEN, receipts()), "none")
                self.assertNotIn("review", entry["review_runs"])
        coding, review, _ = receipts()
        for row, pr in ((dict(review, user={"login": "other"}), OPEN),
                        (dict(review, body=review["body"].replace(scan.BOT_MARKER, "")), OPEN),
                        (dict(review, created_at="invalid"), OPEN),
                        (receipts(SHA)[1], OPEN), (review, dict(OPEN, reviews=[]))):
            with self.subTest(receipt=row, reports=pr["reviews"]):
                self.assertEqual(scan._next_review(CFG_M, legacy(), pr, [coding, row]), "none")

    def test_never_borrows_a_clock_or_replaces_an_explicit_run(self):
        entry = legacy()
        entry["review_runs"]["review"] = {"started": "bad"}
        self.assertEqual(scan._next_review(CFG_M, entry, OPEN, receipts()), "coding-delivered->review")
        self.assertEqual(entry["review_runs"]["review"]["started"], "bad")
        entry = legacy()
        entry["stage"] = "review-recheck"
        self.assertEqual(scan._next_review(CFG_M, entry, OPEN, receipts()), "coding-delivered->review")
        self.assertNotIn("review", entry["review_runs"])

    def test_stale_pending_review_cannot_launch_twice(self):
        labels = [scan.REVIEW_LABEL]
        item = dict(key=KEY, repo=REPO, number=1, phase="review", labels=labels, head=HEAD,
                    pr=7, action="coding-delivered->review", handoff=2)
        issue = dict(issue_item(1, labels), state="open")
        with patch.object(scan, "run", side_effect=[(True, issue), (True, [OPEN])]), \
                patch.object(scan, "_api_rows", return_value=receipts()[:2]):
            self.assertFalse(scan._handoff_current(CFG_M, item, {KEY: legacy()}))

    def test_recovered_adversary_still_needs_verdict_evidence(self):
        for delivered in (False, True):
            with self.subTest(delivered=delivered):
                entry = legacy("adversary")
                reports = rest_reports(verdict="Factory findings:" if delivered else "unverified")
                with patch.object(scan, "_thread_snapshot", return_value=(True, [], [])), \
                        patch.object(scan, "_api_rows", return_value=reports), \
                        patch.object(scan, "add_label", return_value=(True, "")) as add:
                    scan._review_gate(CFG_M, REPO, 1, [scan.REVIEW_LABEL], entry,
                                      "review", dict(OPEN), receipts())
                self.assertIn("adversary", entry["review_runs"])
                self.assertEqual(add.called, delivered)
