#!/usr/bin/env python3
"""Working-label bootstrap tests for scripts/daily-review.py (#28 C5).

The bootstrap check lives on the DAILY path only: the tick's monitor digest must stay
byte-stable (#23 C6) and a review tick is already exactly three gh reads (#23 C4/F4), so
test 5 is a static guard that factory-scan.py never gained `gh label list` while
daily-review.py did. No network: this module's own run() is stubbed, and config fixtures
declare only `owners` + `working_labels`.
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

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
    """Stub the watched repositories and paginated labels.
    A repo listed in `fail` answers with a transport error instead of a label list."""
    labels = labels or {}

    def run(args, timeout=60):
        if args[:3] == ["gh", "repo", "list"]:
            return True, [{"nameWithOwner": r} for r in repos]
        if args[:3] == ["gh", "api", "orgs/aethen22org/repos"]:
            return True, list(repos)
        if args[:4] == ["gh", "api", "--paginate", "--slurp"]:
            repo = args[-1].removeprefix("repos/").partition("/labels")[0]
            if repo in fail:
                return False, "gh: HTTP 500"
            rows = [{"name": n} for n in labels.get(repo, [])]
            return True, [rows[:5], rows[5:]]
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

    def test_invalid_second_page_does_not_report_a_missing_lock(self):
        normal = stub()
        self.patch(lambda args: (True, [[{"name": LOCKS[0]}], None])
                   if "--slurp" in args else normal(args))
        lb = review.label_bootstrap(CFG)
        self.assertEqual(lb["unknown"], [REPO])
        self.assertEqual(lb["gaps"], {})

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
        self.assertIn("/labels?per_page=", review_src)
        self.assertNotIn("/labels?per_page=", scan_src)
        self.assertIn("def label_bootstrap", review_src)


    def test_stall_does_not_abort_report_and_reaches_bootstrap(self):
        """A stall must not kill the daily report (#28 C4).

        The stuck list is built from Counter keys plus their counts; unpacking a 2-tuple
        into `(i, s), n` raised ValueError before the label_bootstrap section ever ran.
        No network: resolve_progress/find_config/run are stubbed, timestamps are recent.
        """
        tmp = tempfile.mkdtemp(prefix="daily-review-stall-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        progress = os.path.join(tmp, "progress.jsonl")
        ts = datetime.now(timezone.utc).isoformat()
        lines = [json.dumps({"ts": ts, "kind": "tick", "actionable": True, "errors": 0})]
        for _ in range(review.STALL_TICKS):
            lines.append(json.dumps({"ts": ts, "kind": "stage", "item": f"{REPO}#9",
                                     "stage": "adversary", "status": "fail",
                                     "duration_s": 200, "worker": "hermes",
                                     "error": "budget expired"}))
        with open(progress, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

        self.patch(stub(labels={REPO: LOCKS}))
        real_resolve = review.resolve_progress
        self.addCleanup(setattr, review, "resolve_progress", real_resolve)
        review.resolve_progress = lambda: progress
        real_argv = review.sys.argv
        self.addCleanup(setattr, review.sys, "argv", real_argv)
        review.sys.argv = ["daily-review.py", "--hours", "24"]

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            review.main()
        text = out.getvalue()
        self.assertIn("CHOKEPOINT:stalled", text)
        self.assertIn(f"{REPO}#9/adversary={review.STALL_TICKS}", text)
        self.assertIn("label_bootstrap repos=1 gaps=0 unknown=0", text)

        report = os.path.join(tmp, "daily-report.json")
        self.assertTrue(os.path.isfile(report), "daily-report.json not written")
        with open(report, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["stalled"], [f"{REPO}#9/adversary"])
        self.assertIn("label_bootstrap", data)


if __name__ == "__main__":
    unittest.main()
