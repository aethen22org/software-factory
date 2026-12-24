#!/usr/bin/env python3
"""Working-label bootstrap tests for scripts/daily-review.py (#28 C5).

The bootstrap check lives on the DAILY path only: the tick's monitor digest must stay
byte-stable (#23 C6) and a review tick is already exactly three gh reads (#23 C4/F4), so
test 5 is a static guard that factory-scan.py never gained `gh label list` while
daily-review.py did. No network: this module's own run() is stubbed, and config fixtures
declare only `owners` + `working_labels`.
"""
import importlib.util
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("daily_review",
                                               os.path.join(ROOT, "scripts", "daily-review.py"))
review = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(review)

REPO = "aethen22org/software-factory"
OTHER = "aethen22/other-repo"
LOCKS = ["factory:working-triage", "factory:working-spec", "factory:working-coding",
         "factory:working-review", "factory:working-adversary",
         "factory:working-review-recheck"]
CFG = {"owners": {"personal": "aethen22", "org": "aethen22org"},
       "working_labels": dict(zip(
           ["triage", "spec", "coding", "review", "adversary", "review-recheck"], LOCKS))}


def stub(repos=(REPO,), labels=None, fail=()):
    """Stub gh: the two owner repo-lists plus `gh label list --repo <repo> --json name`.
    A repo listed in `fail` answers with a transport error instead of a label list."""
    labels = labels or {}

    def run(args, timeout=60):
        if args[:3] == ["gh", "repo", "list"]:
            return True, [{"nameWithOwner": r} for r in repos]
        if args[:3] == ["gh", "api", "orgs/aethen22org/repos"]:
            return True, list(repos)
        if args[:3] == ["gh", "label", "list"]:
            repo = args[args.index("--repo") + 1]
            if repo in fail:
                return False, "gh: HTTP 500"
            return True, [{"name": n} for n in labels.get(repo, [])]
        return False, f"stub: unexpected call {args}"
    return run


class LabelBootstrapTest(unittest.TestCase):
    def setUp(self):
        self._real_run = review.run
        self.addCleanup(setattr, review, "run", self._real_run)

    def patch(self, st):
        review.run = st

    def test_gap_detected_when_working_review_recheck_absent(self):
        self.patch(stub(labels={REPO: LOCKS[:5]}))
        lb = review.label_bootstrap(CFG)
        self.assertEqual(lb["repos"], 1)
        self.assertEqual(lb["gaps"], {REPO: ["factory:working-review-recheck"]})
        self.assertEqual(lb["unknown"], [])
        lines = review.bootstrap_lines(lb)
        self.assertEqual(lines[0], "label_bootstrap repos=1 gaps=1 unknown=0")
        self.assertIn(f"label-bootstrap missing {REPO} factory:working-review-recheck", lines)
        self.assertNotIn("label-bootstrap gaps none", lines)

    def test_clean_report_when_all_six_present(self):
        self.patch(stub(labels={REPO: LOCKS}))
        lb = review.label_bootstrap(CFG)
        self.assertEqual(lb["gaps"], {})
        self.assertEqual(lb["unknown"], [])
        lines = review.bootstrap_lines(lb)
        self.assertIn("label-bootstrap gaps none", lines)
        body = "\n".join(lines)
        self.assertFalse(re.search(r"\d{4}-\d{2}-\d{2}", body), f"timestamp in {body}")
        self.assertFalse(re.search(r"\d{2}:\d{2}:\d{2}", body), f"timestamp in {body}")

    def test_unreadable_label_list_is_unknown_not_zero(self):
        self.patch(stub(fail=(REPO,)))
        lb = review.label_bootstrap(CFG)
        self.assertEqual(lb["unknown"], [REPO])
        self.assertEqual(lb["gaps"], {})                    # never read as "0 missing"
        self.assertNotIn(REPO, lb["gaps"])
        lines = review.bootstrap_lines(lb)
        self.assertEqual(lines[0], "label_bootstrap repos=1 gaps=0 unknown=1")
        self.assertIn(f"label-bootstrap unknown {REPO} gh: HTTP 500", lines)
        self.assertNotIn("label-bootstrap gaps none", lines)

    def test_per_repo_failure_keeps_other_repos(self):
        self.patch(stub(repos=(REPO, OTHER), labels={OTHER: LOCKS[:5]}, fail=(REPO,)))
        lb = review.label_bootstrap(CFG)
        self.assertEqual(lb["repos"], 2)
        self.assertEqual(lb["gaps"], {OTHER: ["factory:working-review-recheck"]})
        self.assertEqual(lb["unknown"], [REPO])
        lines = review.bootstrap_lines(lb)
        self.assertIn(f"label-bootstrap missing {OTHER} factory:working-review-recheck", lines)
        self.assertIn(f"label-bootstrap unknown {REPO} gh: HTTP 500", lines)

    def test_bootstrap_check_absent_from_scan_path(self):
        def src(name):
            with open(os.path.join(ROOT, "scripts", name), encoding="utf-8") as f:
                return f.read()
        scan_src, review_src = src("factory-scan.py"), src("daily-review.py")
        self.assertNotIn("gh label list", scan_src)
        self.assertNotIn("gh label create", scan_src)
        self.assertNotIn("label_bootstrap", scan_src)
        imports = [l for l in scan_src.splitlines()
                   if re.match(r"^\s*(from|import)\s+\S*daily", l)]
        self.assertEqual(imports, [])
        self.assertIn("gh label list", review_src)
        self.assertIn("def label_bootstrap", review_src)


if __name__ == "__main__":
    unittest.main()
