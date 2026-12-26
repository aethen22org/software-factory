#!/usr/bin/env python3
"""Merge-stage gh field tests for scripts/factory-scan.py (issue #20).

gh's REST `pr view` has no reviewThreads and no mergeCommitSha, so open_threads() reads the
paginated REST review-comments endpoint and merge_sha() reads mergeCommit.oid. These tests
assert the COMMAND SHAPE as well as the parsed value: the old stub honored the wrong field
names, which is why the suite was green while real gh could never supply them. No network.

Fixtures carry ONLY keys the REST review-comment payload really sends (id, in_reply_to_id,
path, line, body). `resolved`/`isResolved` are GraphQL thread fields, never present in a REST
comment (#20 review F2), so nothing here fakes them; the resolution blindness is asserted as
an over-count instead.
"""
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tests.test_worker_lifecycle import CFG, KEY, REPO, _StubSubprocess, issue_item

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("factory_scan",
                                              os.path.join(ROOT, "scripts", "factory-scan.py"))
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)

CFG_M = {**CFG, "approve_labels": {"merge": "factory:approve-merge"},
         "approve_comments": {"merge": "factory: approve merge"}}
BUILD = ["bugfix", "factory:review", "factory:ready-to-merge"]
SHA = "a" * 40
HEAD = "b" * 40
OPEN = {"number": 7, "state": "OPEN", "headRefName": "factory-software-factory-1",
        "headRefOid": HEAD, "baseRefName": "main", "isCrossRepository": False,
        "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}
POLICY = {"rebaseMergeAllowed": True, "defaultBranchRef": {"name": "main"}}
STAGES = ("coding", "review", "adversary")


def review_entry(head=HEAD, **extra):
    runs = {stage: {"started": f"2026-12-24T08:0{i}:00Z", "pr": 7, "head": head}
            for i, stage in enumerate(STAGES)}
    return {"branch": OPEN["headRefName"], "phase": "review", "review_runs": runs,
            "run_started_at": runs["adversary"]["started"],
            "coding_attempt": 1, "review_attempt": 1, "adversary_attempt": 1, **extra}


def receipts(head=HEAD):
    return [{"body": f"Factory {stage}: N={head}\nAttempt 1: PR #7\n"
                     f"https://github.com/{REPO}/pull/7\n{scan.BOT_MARKER}",
             "created_at": f"2026-12-24T08:0{i}:30Z", "user": {"login": "Aethen22"}}
            for i, stage in enumerate(STAGES)]


def reports(head=HEAD):
    return [{"body": c["body"].replace(f"https://github.com/{REPO}/pull/7", "Clean; tests passed"),
             "state": "COMMENTED", "submittedAt": c["created_at"], "author": c["user"],
             "commit": {"oid": head}} for c in receipts(head)[1:]]


OPEN["reviews"] = reports()


def rest_reports(head=HEAD, verdict="Factory findings:"):
    rows = [{"state": row["state"], "user": row["author"], "commit_id": row["commit"]["oid"],
             "submitted_at": row["submittedAt"], "body": row["body"]} for row in reports(head)]
    rows[-1]["body"] = rows[-1]["body"].replace("Clean; tests passed", verdict)
    return rows


def review_history(head, started, attempt=1):
    """Ordered handoffs at a verdict test's clock, without supplying any verdicts."""
    entry = review_entry(head, run_started_at=started, adversary_attempt=attempt)
    comments, reviews = receipts(head), rest_reports(head, "PR evidence")
    for i, stage in enumerate(STAGES):
        at = datetime.fromisoformat(started) - timedelta(minutes=2 - i)
        entry["review_runs"][stage]["started"] = at.isoformat()
        comments[i]["created_at"] = (at + timedelta(seconds=30)).isoformat()
        if i:
            reviews[i - 1]["submitted_at"] = at.isoformat()
    for row in (comments[-1], reviews[-1]):
        row["body"] = row["body"].replace("Attempt 1:", f"Attempt {attempt}:")
    return entry, comments, reviews


class MergeFieldTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="factory-merge-fields-")
        self.enterContext(patch.object(scan, "LEDGER", os.path.join(self.tmp, "ledger.json")))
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
                merge=None, thread_read=None, merge_commit=None, checks=None, final=None, policy=None,
                reviews=None):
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
            if "/pulls/" in joined and "/reviews" in joined:
                head = (prs or [OPEN])[0].get("headRefOid", HEAD)
                return reviews if reviews is not None else (True, rest_reports(head))
            if "/events" in joined:
                return True, (events if events is not None else [])
            if "/comments" in joined:
                return True, (comments if comments is not None else receipts())
            if "repo view" in joined:
                return policy if policy is not None else (True, POLICY)
            if args[-1] == scan.PR_FIELDS and "pr view" in joined:
                return final if final is not None else (True, OPEN)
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
                return True, (prs if prs is not None else [OPEN])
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

    def unpin_gate_verifier(self):
        """Use the real actor-verified label check (#7/#15) instead of the pinned stub, so a
        forge-guard regression is caught behind the gate (#20 review F5)."""
        scan.issue_events_actor_label = self.orig["issue_events_actor_label"]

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

    def test_open_threads_counts_one_per_thread_and_replies_fold(self):
        # A reply never opens a thread of its own.
        self.stub_gh(thread_read=(True, [{"id": 2, "in_reply_to_id": 101}]))
        self.assertEqual(scan.open_threads(CFG_M, REPO, 7), (True, 0))
        # One thread with three comments is ONE finding, not three (#20 review F1/F2).
        self.stub_gh(thread_read=(True, [{"id": 10, "in_reply_to_id": None,
                                          "path": "scripts/factory-scan.py", "line": 14,
                                          "body": "finding"},
                                         {"id": 11, "in_reply_to_id": 10, "body": "rebuttal"},
                                         {"id": 12, "in_reply_to_id": 10, "body": "fix note"}]))
        self.assertEqual(scan.open_threads(CFG_M, REPO, 7), (True, 1))
        # A reply-only list counts as zero.
        self.stub_gh(thread_read=(True, [{"id": 20, "in_reply_to_id": 5},
                                         {"id": 21, "in_reply_to_id": 5}]))
        self.assertEqual(scan.open_threads(CFG_M, REPO, 7), (True, 0))
        # Two distinct threads count as two.
        self.stub_gh(thread_read=(True, [{"id": 5, "in_reply_to_id": None},
                                         {"id": 6, "in_reply_to_id": None}]))
        self.assertEqual(scan.open_threads(CFG_M, REPO, 7), (True, 2))
        self.stub_gh(thread_read=(True, []))
        self.assertEqual(scan.open_threads(CFG_M, REPO, 7), (True, 0))

    def test_open_threads_over_counts_resolution_never_under_counts(self):
        # REST review comments have no resolution key, so a thread resolved in the UI still
        # counts as open: the read escalates rather than merging (#20 review F1). No fake
        # `resolved`/`isResolved` key is fed, because gh never sends one on this endpoint.
        self.stub_gh(thread_read=(True, [{"id": 30, "in_reply_to_id": None,
                                          "path": "scripts/factory-scan.py", "line": 14,
                                          "body": "resolved in the UI"}]))
        self.assertEqual(scan.open_threads(CFG_M, REPO, 7), (True, 1))
        # An unexpected element in an array counts as one, never as zero.
        self.stub_gh(thread_read=(True, [{"comments": []}]))
        self.assertEqual(scan.open_threads(CFG_M, REPO, 7), (True, 1))

    def test_open_threads_fail_closed(self):
        self.stub_gh(thread_read=(True, {"comments": []}))
        ok, msg = scan.open_threads(CFG_M, REPO, 7)
        self.assertFalse(ok)
        self.assertIn("review threads unreadable", msg)
        self.stub_gh(thread_read=(False, "gh api: HTTP 500"))
        ok, msg = scan.open_threads(CFG_M, REPO, 7)
        self.assertFalse(ok)
        self.assertIn("review threads unreadable", msg)
        self.stub_gh(thread_read=(True, None))
        ok, msg = scan.open_threads(CFG_M, REPO, 7)
        self.assertFalse(ok)
        self.assertIn("review comments missing", msg)
        self.stub_gh(thread_read=(True, "not json at all"))
        ok, msg = scan.open_threads(CFG_M, REPO, 7)
        self.assertFalse(ok)
        self.assertIn("review threads unreadable", msg)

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
        # No mergeCommitSha fallback exists (#20 review F4), so a payload carrying only that
        # key reads as "" rather than pretending a sha was found.
        self.stub_gh(merge_commit={"mergeCommitSha": SHA})
        self.assertEqual(scan.merge_sha(CFG_M, REPO, 7), "")
        self.stub_gh(merge_commit=(False, "gh pr view: HTTP 404"))
        self.assertEqual(scan.merge_sha(CFG_M, REPO, 7), "")

    # --- merge_stage end-to-end -----------------------------------------------------------
    def test_merge_stage_reaches_merge_write_when_threads_readable(self):
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)], events=self.gate_events(),
                     thread_read=(True, []), merge_commit={"mergeCommit": {"oid": SHA}})
        self.unpin_gate_verifier()
        led = {KEY: review_entry(phase="await-merge", ready_head=HEAD)}
        ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), led)
        self.assertTrue(ok, msg)
        seq = self.calls_text()
        self.assertTrue(any("/events" in c for c in seq), seq)
        self.assertEqual([c for c in self.gh_calls if c[:3] == ["gh", "pr", "merge"]],
                         [["gh", "pr", "merge", "--rebase", "--match-head-commit", HEAD, "--repo", REPO, "7"]])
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
        # #23 C1/C2: the teardown goes through remove_labels() - one porcelain gh issue edit,
        # and the consumed factory:approve-merge is pruned only inside the confirmed block.
        self.assertEqual(seq[i_remove].count("--remove-label"), 3)
        self.assertIn("factory:approve-merge", seq[i_remove])
        self.assertFalse(any(c.startswith("gh api") and "labels" in c for c in seq))
        self.assertEqual(led[KEY]["phase"], "terminal")
        self.assertEqual(led[KEY]["merge_sha"], SHA)
        oks = [l for l in self.logs if l.get("kind") == "merge"]
        self.assertEqual([l["status"] for l in oks], ["ok"])
        self.assertIn(f"merged pr=7 sha={SHA}; checks=none-reported", oks[0]["note"])
        for c in seq:
            self.assertNotIn("reviewThreads", c)
            self.assertNotIn("mergeCommitSha", c)

    def test_no_write_when_preflight_is_uncertain(self):
        for kwargs in ({"events": []}, {"policy": (False, "unavailable")},
                       {"policy": (True, {**POLICY, "rebaseMergeAllowed": False})},
                       {"prs": [{**OPEN, "isCrossRepository": True}]},
                       {"prs": [{**OPEN, "baseRefName": "dev"}]},
                       {"final": (True, {**OPEN, "headRefOid": "c" * 40})},
                       {"final": (True, {**OPEN, "mergeable": "UNKNOWN"})},
                       {"final": (False, "unavailable")}, {"checks": (False, "failed")},
                       {"checks": (True, [{"bucket": "pending"}])},
                       {"comments": [{"body": scan.BOT_MARKER, "created_at": "2026-12-24T09:00:00Z"}]}):
            with self.subTest(kwargs=kwargs):
                self.gh_calls.clear()
                self.stub_gh(**{"events": self.gate_events(), **kwargs})
                led = {KEY: review_entry(ready_head=HEAD)}
                ok, msg = scan.merge_stage(CFG_M, self.merge_item(BUILD + [scan.APPROVE_MERGE]), led)
                self.assertFalse(ok, msg)
                self.assertFalse(any(c[1:3] in (["pr", "merge"], ["issue", "close"]) for c in self.gh_calls))
                self.assertFalse(self.label_adds)

    def test_missing_landing_tip_resumes_without_second_write(self):
        led, item = {KEY: review_entry(ready_head=HEAD)}, self.merge_item(BUILD + [scan.APPROVE_MERGE])
        self.stub_gh(events=self.gate_events(), merge_commit={"mergeCommit": None})
        self.assertFalse(scan.merge_stage(CFG_M, item, led)[0])
        self.assertFalse(self.label_adds)
        self.assertNotIn("issue close", " ".join(self.calls_text()))
        self.stub_gh(events=self.gate_events(), prs=[{**OPEN, "state": "MERGED", "mergeable": "UNKNOWN"}])
        self.assertTrue(scan.merge_stage(CFG_M, item, led)[0])
        self.assertEqual(led[KEY]["merge_sha"], SHA)
        for command in ("merge", "checks"):
            self.assertEqual(sum(c[1:3] == ["pr", command] for c in self.gh_calls), 1)

    def test_landing_survives_closed_issue_between_real_ticks(self):
        # No scan_issues/load_ledger/merge_stage stubs. The second open listing is
        # empty, and the closed listing invites a purge on BOTH ticks.
        self.enterContext(patch.multiple(scan, resolve_locations=lambda: (CFG_M, {}),
                                         repo_list=lambda cfg: ([REPO], []), _LIVENESS_CHANGED=[]))
        labels = BUILD + [scan.APPROVE_MERGE]
        for failure in ("tip", "done", "prune"):
            with self.subTest(failure=failure):
                self.gh_calls.clear()
                self.logs.clear()
                scan.save_ledger({KEY: review_entry(phase="await-merge", ready_head=HEAD)})
                issues, prs = [issue_item(1, labels)], [OPEN]
                gh = self.stub_gh(issues, events=self.gate_events(), prs=prs)
                self.unpin_gate_verifier()
                add = scan.add_label
                closed = {**issue_item(1, labels), "state": "closed"}

                def run(args, timeout=60):
                    if args[:3] == ["gh", "pr", "merge"]:
                        checkpoint = scan.load_ledger()[KEY]["landing"]
                        self.assertEqual((checkpoint["pr"], checkpoint["head"]), (7, HEAD))
                    if f"repos/{REPO}/issues?state=closed" in args:
                        return True, [{"number": 1, "state": "closed"}]
                    if args == ["gh", "api", f"repos/{REPO}/issues/1"]:
                        return True, closed
                    if issues and failure == "tip" and args[-1] == "mergeCommit":
                        return True, {"mergeCommit": None}
                    if issues and failure == "prune" and "--remove-label" in args:
                        return False, "unavailable"
                    return gh(args, timeout)

                def add_label(repo, num, label):
                    if issues and failure == "done" and label == scan.DONE:
                        return False, "unavailable"
                    closed["labels"].append({"name": label})
                    return add(repo, num, label)

                scan.run, scan.add_label = run, add_label
                with redirect_stdout(io.StringIO()) as digest:
                    scan.main()
                    first = scan.load_ledger()[KEY]
                    self.assertIn("landing", first)
                    self.assertNotIn("merge_sha", first)
                    self.assertEqual(scan.purge_closed(CFG_M, {KEY: dict(first, phase="blocked")},
                                                       {KEY: "closed"}), [])
                    issues.clear()
                    prs[:] = [dict(OPEN, state="MERGED", mergeable="UNKNOWN")]
                    scan.main()
                self.assertIn(f"{KEY} await-merge resume-landing", digest.getvalue())
                for oid in (HEAD, SHA):
                    self.assertNotIn(oid, digest.getvalue())
                pending = json.loads(Path(scan.STATE, "pending.json").read_text(encoding="utf-8"))
                self.assertTrue(pending["merges"][0]["ok"], pending)
                saved = scan.load_ledger()[KEY]
                self.assertEqual((saved["phase"], saved["merge_sha"]), ("terminal", SHA))
                self.assertNotIn("landing", saved)
                for cmd in ("merge", "checks"):
                    self.assertEqual(sum(c[1:3] == ["pr", cmd] for c in self.gh_calls), 1)
                self.assertEqual(sum(c[1:3] == ["issue", "close"] for c in self.gh_calls),
                                 0 if failure == "tip" else 1)
                self.assertEqual(sum("--add-label" in c and scan.DONE in c for c in self.gh_calls), 1)
                self.assertTrue(any("--remove-label" in c for c in self.gh_calls))
                merges = [ev for ev in self.logs if ev["kind"] == "merge"]
                self.assertEqual([ev["status"] for ev in merges], ["blocked", "ok"])
                self.assertIn(f"sha={SHA}; checks=none-reported", merges[-1]["note"])

    def test_pending_landing_never_authorizes_a_new_merge_or_another_pr(self):
        item = dict(self.merge_item(BUILD), action="resume-landing", closed=True)
        led = {KEY: {"landing": {"pr": 7, "head": HEAD, "submitted": True}}}
        for pr in (OPEN, dict(OPEN, state="MERGED", number=9), dict(OPEN, state="MERGED", headRefOid=SHA)):
            self.stub_gh(prs=[pr])
            self.assertFalse(scan.merge_stage(CFG_M, item, led)[0])
            self.assertIn("landing", led[KEY])
        self.assertFalse(self.label_adds)
        self.assertFalse(any(c[1:3] == ["pr", "merge"] or c[1] == "issue" for c in self.gh_calls))

    def test_lockless_review_and_old_counters_never_advance_without_their_receipts(self):
        issue = issue_item(1, [scan.REVIEW_LABEL])
        coding, review, adversary = receipts()
        for report in ([], [dict(review, user={"login": "other"})],
                       [dict(review, created_at="2026-12-24T08:00:40Z", updated_at=review["created_at"])],
                       [dict(review, body=review["body"].replace("Attempt 1", "Attempt 2"))],
                       [dict(review, body=review["body"].replace("PR #7", "PR #9"))],
                       [dict(review, body=review["body"].replace(scan.BOT_MARKER, ""))],
                       [receipts(SHA)[1]]):
            with self.subTest(report=report):
                entry = review_entry(stage="review", lock=None)
                self.stub_gh([issue], comments=[coding, *report, adversary])
                _, work = scan.scan_issues(CFG_M, [REPO], {KEY: entry})
                self.assertEqual([w["action"] for w in work], ["coding-delivered->review"])
        self.stub_gh([issue], comments=[coding, review])
        _, work = scan.scan_issues(CFG_M, [REPO], {KEY: review_entry()})
        self.assertEqual([w["action"] for w in work], ["review-delivered->adversary"])
        bare = {"coding_attempt": 3, "review_attempt": 4, "adversary_attempt": 1}
        self.assertEqual(scan._next_review(CFG_M, bare, OPEN, receipts()), "none")
        for missing in (None, [], [review, adversary]):
            self.assertEqual(scan._next_review(CFG_M, review_entry(), OPEN, missing), "none")
        self.assertFalse(self.label_adds)

    def test_issue_receipts_cannot_replace_missing_or_wrong_pr_reports(self):
        review, adversary = reports()
        for missing in ([], [adversary], [dict(review, state="DISMISSED")],
                        [dict(review, commit={"oid": SHA})], [dict(review, author={"login": "other"})],
                        [dict(review, submittedAt="2026-12-24T08:00:00Z")],
                        [dict(review, submittedAt="2026-12-24T08:02:31Z")],
                        [dict(review, body=review["body"].replace("Attempt 1", "Attempt 2"))]):
            with self.subTest(reviews=missing):
                self.assertEqual(scan._next_review(CFG_M, review_entry(), dict(OPEN, reviews=missing), receipts()),
                                 "coding-delivered->review")
        self.assertEqual(scan._next_review(CFG_M, review_entry(), dict(OPEN, reviews=[review]), receipts()),
                         "review-delivered->adversary")

    def test_changed_head_invalidates_review_adversary_and_readiness(self):
        entry = review_entry(ready_head=HEAD)
        moved = dict(OPEN, headRefOid=SHA)
        self.stub_gh([issue_item(1, [scan.REVIEW_LABEL])], prs=[moved])
        _, work = scan.scan_issues(CFG_M, [REPO], {KEY: entry})
        self.assertEqual([(w["action"], w["head"]) for w in work], [("coding-delivered->review", SHA)])
        self.assertNotIn("ready_head", entry)
        # Even a ready label and a fresh approval cannot stand in for the missing verdict.
        self.stub_gh(events=self.gate_events(), comments=receipts()[:-1])
        item = self.merge_item(BUILD + [scan.APPROVE_MERGE])
        self.assertFalse(scan.merge_stage(CFG_M, item, {KEY: review_entry(ready_head=HEAD)})[0])
        self.assertNotIn("pr merge", " ".join(self.calls_text()))
        self.assertFalse(self.label_adds)

    def test_conflict_requires_new_head_and_ordered_reports(self):
        entry = review_entry(SHA, ready_head=HEAD)
        self.stub_gh(prs=[{**OPEN, "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}])
        action, _, _ = scan._review_gate(CFG_M, REPO, 1, [scan.REVIEW_LABEL], entry, "review")
        self.assertEqual(action, "repair-required")
        self.assertNotIn("ready_head", entry)
        self.assertFalse(self.label_adds)
        new = {**OPEN, "headRefOid": SHA, "reviews": reports(SHA)}
        comments = []
        self.assertEqual(scan._next_review(CFG_M, entry, new, comments), "repair-required")
        rows = receipts(SHA)
        rows[0]["body"] = f"Factory repair: H={HEAD} B={'c' * 40} N={SHA}\nTests passed: suite\n{scan.BOT_MARKER}"
        for row, expected in zip(rows, ("coding-delivered->review", "review-delivered->adversary", "")):
            comments.append(row)
            self.assertEqual(scan._next_review(CFG_M, entry, new, comments), expected)
        stale = [{**self.gate_events()[0], "created_at": "2026-12-24T07:00:00Z"}]
        self.stub_gh(events=stale, comments=comments, prs=[new])
        self.assertFalse(scan.merge_stage(CFG_M, self.merge_item(BUILD + [scan.APPROVE_MERGE]), {KEY: entry})[0])
        self.assertNotIn("pr merge", " ".join(self.calls_text()))

    def test_repaired_head_descendant_needs_fresh_evidence_not_another_rewrite(self):
        """#40 F1: an adversary fix pushed after the repair (N -> N2) is a descendant, not a
        new conflict. It must never ask for repair again - repair-pr.py refuses an up-to-date
        branch, so that request deadlocks - and it must not merge without head-specific proof."""
        entry = review_entry("d" * 40, repair={"pr": OPEN["number"], "H": HEAD})
        repaired = {**OPEN, "headRefOid": SHA}
        descendant = {**OPEN, "headRefOid": "d" * 40, "reviews": reports("d" * 40)}
        comments = [{"body": f"Factory repair: H={HEAD} B={'c' * 40} N={SHA}\nTests passed: suite\n"
                             + scan.BOT_MARKER, "user": {"login": "Aethen22"},
                     "created_at": "2026-12-24T07:30:00Z"}]
        self.assertEqual(scan._next_review(CFG_M, entry, repaired, comments), "coding-delivered->review")
        self.assertEqual(scan._next_review(CFG_M, entry, descendant, comments), "coding-delivered->review")
        for row, expected in zip(receipts("d" * 40)[1:], ("review-delivered->adversary", "")):
            comments.append(row)
            self.assertEqual(scan._next_review(CFG_M, entry, descendant, comments), expected)
        # Evidence pinned to N2 never retires the older head: descendant proof is head-specific.
        self.assertEqual(scan._next_review(CFG_M, entry, repaired, comments), "coding-delivered->review")
        # Exercise the real readiness and landing gates, not just the receipt parser.
        fresh = [{**self.gate_events()[0], "created_at": "2026-12-24T12:00:00Z"}]
        item = self.merge_item(BUILD + [scan.APPROVE_MERGE])
        for missing in range(len(comments)):
            partial = comments[:missing] + comments[missing + 1:]
            self.stub_gh(events=fresh, comments=partial, prs=[descendant], final=(True, descendant))
            incomplete = dict(entry, ready_head=descendant["headRefOid"])
            self.assertFalse(scan.merge_stage(CFG_M, item, {KEY: incomplete})[0])
        stale = [{**self.gate_events()[0], "created_at": "2026-12-24T07:00:00Z"}]
        self.stub_gh(events=stale, comments=comments, prs=[descendant], final=(True, descendant))
        scan._review_gate(CFG_M, REPO, 1, [scan.REVIEW_LABEL], entry, "review", comments=comments)
        self.assertEqual(self.label_adds, [scan.READY_TO_MERGE])
        self.assertEqual(entry["ready_head"], descendant["headRefOid"])
        self.assertFalse(scan.merge_stage(CFG_M, item, {KEY: entry})[0])  # pre-repair gate
        self.assertNotIn("pr merge", " ".join(self.calls_text()))
        self.stub_gh(events=fresh, comments=comments, prs=[descendant], final=(True, descendant))
        led = {KEY: entry}
        ok, msg = scan.merge_stage(CFG_M, item, led)
        self.assertTrue(ok, msg)
        self.assertEqual(led[KEY]["merge_sha"], SHA)
        self.assertEqual([c[5] for c in self.gh_calls if c[1:3] == ["pr", "merge"]], ["d" * 40])

    def test_repair_receipt_naming_the_original_head_is_rejected(self):
        """#40 F1 fail-closed: a receipt whose N equals H proves nothing was rewritten."""
        entry = {"repair": {"pr": OPEN["number"], "H": HEAD}}
        comments = [{"body": f"Factory repair: H={HEAD} B={'c' * 40} N={HEAD}\nTests passed: suite\n"
                             + scan.BOT_MARKER, "user": {"login": "Aethen22"},
                     "created_at": "2026-12-24T10:00:00Z"}]
        self.assertEqual(scan._next_review(CFG_M, entry, {**OPEN, "headRefOid": SHA}, comments),
                         "repair-required")

    def test_merge_stage_blocks_without_merge_when_threads_unreadable(self):
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)], events=self.gate_events(),
                     thread_read=(False, "gh api: HTTP 500"))
        self.unpin_gate_verifier()
        led = {KEY: review_entry(phase="await-merge", ready_head=HEAD)}
        ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), led)
        self.assertFalse(ok)
        self.assertIn("review threads unreadable", msg)
        self.assertTrue(any("/events" in c for c in self.calls_text()),
                        "the gate must run through the real actor-verified label check")
        self.assertNotIn("pr merge", " ".join(self.calls_text()))
        self.assertEqual(self.label_adds, [])
        self.assertNotIn("--remove-label", " ".join(self.calls_text()))
        blocked = [l for l in self.logs if l.get("kind") == "merge"]
        self.assertEqual([l["status"] for l in blocked], ["blocked"])

    def test_merge_stage_fails_closed_on_missing_review_pages(self):
        labels = BUILD + ["factory:approve-merge"]
        for reviews in ((False, "timeout"), (True, None), (True, "[]\n{}")):
            self.stub_gh(events=self.gate_events(), reviews=reviews)
            self.unpin_gate_verifier()
            ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), {KEY: review_entry(ready_head=HEAD)})
            self.assertFalse(ok)
            self.assertIn("review bodies unreadable", msg)
            self.assertNotIn("pr merge", " ".join(self.calls_text()))

    def test_merge_reuses_spawn_head_to_retire_proved_fix(self):
        labels = BUILD + ["factory:approve-merge"]
        old, new = "a" * 40, "b" * 40
        body = ("Factory findings: F10 file:1\nFactory verdict: F10 fixed\n"
                f"Factory head: {new}")
        self.stub_gh(events=self.gate_events(), reviews=(True, rest_reports(new, body)))
        self.unpin_gate_verifier()
        entry = review_entry(ready_head=new, spawn_head=old, spawn_repo=REPO)
        with patch.object(scan, "_remote_head", return_value=new), \
                patch.object(scan, "_descendant", return_value=True) as ancestry:
            ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), {KEY: entry})
        self.assertTrue(ok, msg)
        ancestry.assert_called_once_with(REPO, old, new)
        self.assertIn(f"pr merge --rebase --match-head-commit {new}", " ".join(self.calls_text()))

    def test_merge_stage_escalates_on_open_threads(self):
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)], events=self.gate_events(),
                     thread_read=(True, [{"id": 5, "in_reply_to_id": None,
                                          "path": "scripts/factory-scan.py", "line": 14},
                                         {"id": 6, "in_reply_to_id": None,
                                          "path": "scripts/factory-scan.py", "line": 22}]))
        self.unpin_gate_verifier()
        led = {KEY: review_entry(phase="await-merge", ready_head=HEAD)}
        ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), led)
        self.assertFalse(ok)
        self.assertIn("open review threads", msg)
        self.assertIn("resolved in the UI still counts as open", msg)
        self.assertTrue(any("/events" in c for c in self.calls_text()),
                        "the gate must run through the real actor-verified label check")
        self.assertNotIn("pr merge", " ".join(self.calls_text()))
        self.assertEqual(self.label_adds, ["factory:escalated"])
        self.assertEqual([l["status"] for l in self.logs if l.get("kind") == "merge"],
                         ["escalated"])


if __name__ == "__main__":
    unittest.main()
