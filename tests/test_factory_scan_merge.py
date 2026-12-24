#!/usr/bin/env python3
"""Merge-stage gh field tests for scripts/factory-scan.py (issue #20).

gh's REST `pr view` has no reviewThreads and no mergeCommitSha, so open_threads() reads the
paginated REST review-comments endpoint and merge_sha() reads mergeCommit.oid. These tests
assert the COMMAND SHAPE as well as the parsed value: the old stub honored the wrong field
names, which is why the suite was green while real gh could never supply them. No network.
"""
import importlib.util
import os
import subprocess
import tempfile
import unittest

from tests.test_worker_lifecycle import CFG, KEY, REPO, _StubSubprocess, issue_item

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("factory_scan",
                                              os.path.join(ROOT, "scripts", "factory-scan.py"))
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)

CFG_M = {**CFG, "approve_labels": {"merge": "factory:approve-merge"},
         "approve_comments": {"merge": "factory: approve merge"}}
BUILD = ["bugfix", "factory:review", "factory:ready-to-merge"]
SHA = "abcdef0123456789"


class MergeFieldTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="factory-merge-fields-")
        scan.REPO_ROOT = self.tmp
        scan.STATE = os.path.join(self.tmp, "state")
        scan.RUNS = os.path.join(self.tmp, "runs")
        scan.PROGRESS = os.path.join(self.tmp, "progress.jsonl")
        self.orig = {}
        for name in ("REPO_ROOT", "STATE", "RUNS", "PROGRESS", "subprocess", "run",
                     "gate_comment", "issue_events_actor_label", "add_label",
                     "log_progress", "graphql"):
            self.orig[name] = getattr(scan, name)
        self.logs, self.gh_calls, self.label_adds = [], [], []
        scan.subprocess = _StubSubprocess(subprocess, [])
        scan.log_progress = lambda ev: self.logs.append(ev)
        scan.graphql = lambda *a, **k: (False, "no projects token in .env (GH_PROJECTS_TOKEN)")
        self.stub_gh([issue_item(1, ["factory:queued"])])

    def tearDown(self):
        for name, value in self.orig.items():
            setattr(scan, name, value)

    def stub_gh(self, issues=None, comments=None, events=None, prs=None, state=None,
                merge=None, thread_read=None, merge_commit=None, checks=None):
        """Fake gh. The api /pulls/<pr>/comments branch is matched BEFORE the generic
        /comments branch, and NOTHING here fakes reviewThreads or mergeCommitSha."""
        self.thread_read = thread_read if thread_read is not None else (True, [])
        self.merge_commit = merge_commit if merge_commit is not None else {
            "mergeCommit": {"oid": SHA}}

        def fake_run(args, timeout=60):
            self.gh_calls.append(list(args))
            joined = " ".join(args)
            if "api" in joined and "/pulls/" in joined and "/comments" in joined:
                return self.thread_read
            if "/events" in joined:
                return True, (events if events is not None else [])
            if "/comments" in joined:
                return True, (comments if comments is not None else [])
            if "pr view" in joined and "mergeCommit" in joined:
                return True, self.merge_commit
            if "pr view" in joined and "state" in joined:
                return True, {"state": state if state is not None else "MERGED"}
            if "pr checks" in joined:
                return checks if checks is not None else (
                    False, "no checks reported on the 'factory-software-factory-1' branch")
            if "pr merge" in joined:
                return merge if merge is not None else (True, "")
            if "pr list" in joined:
                return True, (prs if prs is not None else
                              [{"number": 7, "headRefName": "factory-software-factory-1"}])
            if "/issues" in joined:
                return True, (issues if issues is not None else [])
            return True, ""

        scan.run = fake_run
        scan.gate_comment = lambda *a, **k: None
        scan.issue_events_actor_label = lambda *a, **k: False

        def fake_add_label(repo, num, label):
            self.gh_calls.append(["gh", "issue", "edit", str(num), "--repo", repo,
                                  "--add-label", label])
            self.label_adds.append(label)
            return True, ""

        scan.add_label = fake_add_label
        return fake_run

    def calls_text(self):
        return [" ".join(c) for c in self.gh_calls]

    def merge_item(self, labels):
        return {"key": KEY, "repo": REPO, "number": 1, "phase": "await-merge",
                "action": "approve-merge->merge", "approved": {"merge": True},
                "signal": None, "labels": labels}

    def gate_events(self):
        return [{"event": "labeled", "label": {"name": "factory:approve-merge"},
                 "actor": {"login": "Aethen22"}, "created_at": "2026-12-24T09:00:00Z"}]

    # --- open_threads: endpoint shape -------------------------------------------------------
    def test_open_threads_uses_api_comments_endpoint(self):
        self.stub_gh(thread_read=(True, [{"id": 1, "in_reply_to_id": None}]))
        ok, threads = scan.open_threads(CFG_M, REPO, 7)
        self.assertTrue(ok)
        self.assertEqual(threads, 1)
        self.assertIn(["gh", "api", "--paginate", f"repos/{REPO}/pulls/7/comments"],
                      self.gh_calls)
        for c in self.calls_text():
            self.assertNotIn("reviewThreads", c)

    def test_open_threads_counts_replies_and_resolved_as_zero(self):
        self.stub_gh(thread_read=(True, [{"id": 2, "in_reply_to_id": 101}]))
        self.assertEqual(scan.open_threads(CFG_M, REPO, 7), (True, 0))
        self.stub_gh(thread_read=(True, [{"id": 3, "in_reply_to_id": None,
                                          "resolved": True}]))
        self.assertEqual(scan.open_threads(CFG_M, REPO, 7), (True, 0))
        self.stub_gh(thread_read=(True, [{"id": 4, "in_reply_to_id": None,
                                          "isResolved": True}]))
        self.assertEqual(scan.open_threads(CFG_M, REPO, 7), (True, 0))
        self.stub_gh(thread_read=(True, []))
        self.assertEqual(scan.open_threads(CFG_M, REPO, 7), (True, 0))

    def test_open_threads_fail_closed(self):
        self.stub_gh(thread_read=(False, "gh api: HTTP 500"))
        ok, msg = scan.open_threads(CFG_M, REPO, 7)
        self.assertFalse(ok)
        self.assertIn("review threads unreadable", msg)
        self.stub_gh(thread_read=(True, None))
        ok, msg = scan.open_threads(CFG_M, REPO, 7)
        self.assertFalse(ok)
        self.assertIn("review comments missing", msg)

    # --- merge_sha: mergeCommit.oid -------------------------------------------------------
    def test_merge_sha_reads_merge_commit_oid(self):
        self.stub_gh(merge_commit={"mergeCommit": {"oid": SHA}})
        self.assertEqual(scan.merge_sha(CFG_M, REPO, 7), SHA)
        self.assertIn(["gh", "pr", "view", "7", "--repo", REPO, "--json", "mergeCommit"],
                      self.gh_calls)
        for c in self.calls_text():
            self.assertNotIn("mergeCommitSha", c)
            self.assertNotIn("reviewThreads", c)
        self.stub_gh(merge_commit={"mergeCommit": None})
        self.assertEqual(scan.merge_sha(CFG_M, REPO, 7), "")
        self.stub_gh(merge_commit=(False, "gh pr view: HTTP 404"))
        self.assertEqual(scan.merge_sha(CFG_M, REPO, 7), "")

    # --- merge_stage end-to-end -----------------------------------------------------------
    def test_merge_stage_reaches_merge_write_when_threads_readable(self):
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)], events=self.gate_events(),
                     thread_read=(True, []), merge_commit={"mergeCommit": {"oid": SHA}})
        scan.issue_events_actor_label = self.orig["issue_events_actor_label"]
        led = {KEY: {"phase": "await-merge", "branch": "factory-software-factory-1"}}
        ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), led)
        self.assertTrue(ok, msg)
        seq = self.calls_text()
        self.assertTrue(any(c.startswith("gh pr merge --squash") for c in seq), seq)
        i_merge = next(i for i, s in enumerate(seq) if "pr merge" in s)
        i_close = next(i for i, s in enumerate(seq) if "issue close" in s)
        i_done = next(i for i, s in enumerate(seq)
                      if "--add-label" in s and "factory:done" in s)
        i_remove = next(i for i, s in enumerate(seq) if "--remove-label" in s)
        self.assertLess(i_merge, i_close)
        self.assertLess(i_close, i_done)
        self.assertLess(i_done, i_remove)
        self.assertIn("factory:review", seq[i_remove])
        self.assertIn("factory:ready-to-merge", seq[i_remove])
        self.assertEqual(led[KEY]["phase"], "terminal")
        self.assertEqual(led[KEY]["merge_sha"], SHA)
        oks = [l for l in self.logs if l.get("kind") == "merge"]
        self.assertEqual([l["status"] for l in oks], ["ok"])
        self.assertIn(f"merged pr=7 sha={SHA}; checks=none-reported", oks[0]["note"])
        for c in seq:
            self.assertNotIn("reviewThreads", c)
            self.assertNotIn("mergeCommitSha", c)

    def test_merge_stage_blocks_without_merge_when_threads_unreadable(self):
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)], events=self.gate_events(),
                     thread_read=(False, "gh api: HTTP 500"))
        led = {KEY: {"phase": "await-merge", "branch": "factory-software-factory-1"}}
        ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), led)
        self.assertFalse(ok)
        self.assertIn("review threads unreadable", msg)
        self.assertNotIn("pr merge", " ".join(self.calls_text()))
        self.assertEqual(self.label_adds, [])
        self.assertNotIn("--remove-label", " ".join(self.calls_text()))
        blocked = [l for l in self.logs if l.get("kind") == "merge"]
        self.assertEqual([l["status"] for l in blocked], ["blocked"])

    def test_merge_stage_escalates_on_open_threads(self):
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)], events=self.gate_events(),
                     thread_read=(True, [{"id": 5, "in_reply_to_id": None},
                                         {"id": 6, "in_reply_to_id": None}]))
        led = {KEY: {"phase": "await-merge", "branch": "factory-software-factory-1"}}
        ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), led)
        self.assertFalse(ok)
        self.assertIn("open review threads", msg)
        self.assertNotIn("pr merge", " ".join(self.calls_text()))
        self.assertEqual(self.label_adds, ["factory:escalated"])
        self.assertEqual([l["status"] for l in self.logs if l.get("kind") == "merge"],
                         ["escalated"])


if __name__ == "__main__":
    unittest.main()
