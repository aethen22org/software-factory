"""A clean descendant can complete a repair but cannot stand in for review (#52)."""
import unittest
from unittest.mock import patch

from tests.test_factory_scan_merge import CFG_M, HEAD, OPEN, REPO, SHA, receipts, review_entry, scan


class RepairRetirement(unittest.TestCase):
    def setUp(self):
        self.entry = review_entry(stage="coding", repair={"pr": 7, "H": SHA}, ready_head=HEAD)
        self.entry["review_runs"] = {"coding": self.entry["review_runs"]["coding"]}
        self.pr = dict(OPEN)
        self.ancestry = self.enterContext(patch.object(scan, "_descendant", return_value=True))
        self.add = self.enterContext(patch.object(scan, "add_label"))
        self.enterContext(patch.object(scan, "log_progress"))
        self.enterContext(patch.object(scan, "run", return_value=(True, [self.pr])))

    def gate(self):
        return scan._review_gate(CFG_M, REPO, 1, [scan.REVIEW_LABEL], self.entry, "review",
                                 comments=receipts())[0]

    def test_descendant_retires_lease_and_folds_coding_on_the_same_scan(self):
        self.assertEqual(self.gate(), "coding-delivered->review")
        self.ancestry.assert_called_once_with(REPO, SHA, HEAD)
        self.assertNotIn("repair", self.entry)
        self.assertNotIn("ready_head", self.entry)
        self.add.assert_not_called()
        # A second tick must still require review, even with old attempt counters.
        self.assertEqual(self.gate(), "coding-delivered->review")
        self.ancestry.assert_called_once()
        ok, ready, _ = scan.ready_to_merge(
            CFG_M, REPO, 1, [scan.REVIEW_LABEL], self.entry, pr=7, snapshot=self.pr,
            findings=(True, [], scan.ReviewEvidence(True, True)), comments=receipts())
        self.assertTrue(ok)
        self.assertFalse(ready)

    def test_branch_checks_can_wait_for_review_after_the_conflict_is_gone(self):
        self.pr["mergeStateStatus"] = "BLOCKED"
        self.assertEqual(self.gate(), "coding-delivered->review")
        self.assertNotIn("repair", self.entry)
        self.add.assert_not_called()

    def test_conflict_unchanged_tip_wrong_pr_or_unknown_status_keep_the_lease(self):
        for changes in (dict(mergeable="CONFLICTING"), dict(mergeStateStatus="DIRTY"),
                        dict(headRefOid=SHA), dict(number=8), dict(mergeable="UNKNOWN")):
            with self.subTest(changes=changes):
                self.pr.update(OPEN, **changes)
                self.assertEqual(self.gate(), "repair-required")
                self.assertEqual(self.entry["repair"], {"pr": 7, "H": SHA})
        self.ancestry.assert_not_called()
        self.add.assert_not_called()

    def test_rewrite_or_unreadable_history_cannot_use_an_ordinary_receipt(self):
        for result in (False, None):
            with self.subTest(result=result):
                self.ancestry.return_value = result
                self.assertEqual(self.gate(), "repair-required")
                self.assertEqual(self.entry["repair"], {"pr": 7, "H": SHA})
        self.add.assert_not_called()
