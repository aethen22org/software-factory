#!/usr/bin/env python3
"""Label-precedence and gate-read tests for scripts/factory-scan.py (issue #13).

Covers spec section 9: factory:ready-to-merge outranks factory:review / factory:coding, the
in-flight lock and terminal/escalated guardrails stay above it, the merge gate is verified from
actor-checked events (paginated) or an exact non-bot owner comment, and the merge teardown order
cannot leave an item untracked. No network: run(), graphql and the gate helpers are stubbed.

The stub machinery is reused from tests/test_worker_lifecycle.py (_StubSubprocess, issue_item,
CFG/REPO/KEY). Note that the lifecycle stub_gh pins issue_events_actor_label to False and
gate_comment to None; merge-gate tests override the pin explicitly and restore the real
gate_comment when they need bot-marker behaviour.
"""
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from tests.test_factory_scan_merge import HEAD, OPEN, POLICY, SHA, receipts, rest_reports, review_entry

from tests.test_worker_lifecycle import CFG, KEY, REPO, _StubSubprocess, issue_item

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("factory_scan",
                                              os.path.join(ROOT, "scripts", "factory-scan.py"))
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)

# CFG has no approve_labels; the merge gate needs the merge stage mapping (config.yaml:40).
CFG_M = {**CFG, "approve_labels": {"merge": "factory:approve-merge"},
         "approve_comments": {"merge": "factory: approve merge"}}
BUILD = ["bugfix", "factory:review", "factory:ready-to-merge"]


class PrecedenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="factory-precedence-")
        scan.LEDGER = os.path.join(self.tmp, "ledger.json")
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
        # No projects token: the card step must degrade to card=none, never raise (spec S5-6).
        scan.graphql = lambda *a, **k: (False, "no projects token in .env (GH_PROJECTS_TOKEN)")
        self.stub_gh([issue_item(1, ["factory:queued"])])

    def tearDown(self):
        for name, value in self.orig.items():
            setattr(scan, name, value)

    def stub_gh(self, issues=None, comments=None, events=None, prs=None,
                pr_view=None, checks=None, merge=None):
        """Mirrors LifecycleTest.stub_gh: pins the gate helpers, records every gh call.
        The pins are overridable per test via scan.gate_comment / scan.issue_events_actor_label."""
        self.checks, self.merge, self.pr_view = checks, merge, pr_view

        def fake_run(args, timeout=60):
            self.gh_calls.append(list(args))
            joined = " ".join(args)
            if "/events" in joined:
                return True, (events if events is not None else [])
            if "/pulls/" in joined and "/reviews" in joined:
                return True, rest_reports()
            if "/issues/1/comments" in joined:
                return True, receipts() + [c for c in comments or [] if "path" not in c]
            if "/comments" in joined:
                return True, (comments or [])
            if "pr checks" in joined:
                return self.checks if self.checks is not None else (True, [{"bucket": "pass"}])
            if "pr merge" in joined:
                return self.merge if self.merge is not None else (True, "")
            if "repo view" in joined:
                return True, POLICY
            if "pr view" in joined and args[-1] == scan.PR_FIELDS:
                return True, OPEN
            if "pr view" in joined:
                return True, (self.pr_view or {"state": "MERGED",
                                               "mergeCommit": {"oid": SHA}})
            if "pr list" in joined:
                return True, [{**OPEN, **p} for p in (prs or [])]
            if "/issues" in joined:
                return True, (issues or [])
            return True, ""

        scan.run = fake_run
        scan.gate_comment = lambda *a, **k: None
        scan.issue_events_actor_label = lambda *a, **k: False
        # add_label records a write in the SAME ordered sequence as gh calls, so teardown
        # ordering (#13 s3 steps 5/6) is actually asserted, not just label contents (#13 F3).
        def fake_add_label(repo, num, label):
            self.gh_calls.append(["gh", "issue", "edit", str(num), "--add-label", label])
            self.label_adds.append(label)
            return True, ""

        scan.add_label = fake_add_label
        return fake_run

    def merge_item(self, labels):
        return {"key": KEY, "repo": REPO, "number": 1, "phase": "await-merge",
                "action": "approve-merge->merge", "approved": {"merge": True},
                "signal": None, "labels": labels}

    # --- spec S2: precedence -------------------------------------------------------------
    def test_ready_to_merge_beats_review(self):
        self.assertEqual(scan.phase_from_labels(["bugfix", "factory:review",
                                                 "factory:ready-to-merge"]), "await-merge")

    def test_ready_to_merge_beats_coding(self):
        self.assertEqual(scan.phase_from_labels(["factory:coding",
                                                 "factory:ready-to-merge"]), "await-merge")

    def test_in_flight_lock_still_wins(self):
        led = {KEY: {"phase": "review-in-flight", "lock": "factory:working-review",
                     "stage": "review", "pid": 999999,
                     "run_started_at": "2026-12-23T12:00:00+00:00"}}
        self.stub_gh([issue_item(1, ["factory:working-review", "factory:ready-to-merge"])])
        scan.issue_events_actor_label = lambda *a, **k: True
        lines, work = scan.scan_issues(CFG_M, [REPO], led)
        self.assertEqual(lines, [f"{KEY} review-in-flight orphan-review->respawn"])
        self.assertNotIn("approve-merge->merge", [w["action"] for w in work])

    def test_terminal_and_escalated_guardrails_unchanged(self):
        self.assertEqual(scan.phase_from_labels(["factory:done", "factory:ready-to-merge"]),
                         "terminal")
        self.assertEqual(scan.phase_from_labels(["factory:blocked", "factory:ready-to-merge"]),
                         "terminal")
        self.assertEqual(scan.phase_from_labels(["factory:escalated", "factory:ready-to-merge"]),
                         "escalated")

    def test_stage_order_below_ready_to_merge_unchanged(self):
        self.assertEqual(scan.phase_from_labels(["factory:review"]), "review")
        # #23 adversary F3: factory:review-recheck had no writer and is not in the repo's label
        # inventory, so the precedence branch reading it is gone (see control-plane.md). The
        # recheck stage is precedence-visible only through its LOCK (#23 C5), and #13's order
        # still holds: await-merge outranks every stage label.
        # Nothing writes that label, so alone it carries no state; with factory:review present
        # the item reads as review (the recheck itself is only ever the lock phase below).
        self.assertEqual(scan.phase_from_labels(["factory:review-recheck"]), "untracked")
        self.assertEqual(scan.phase_from_labels(["factory:review-recheck", "factory:review"]),
                         "review")
        self.assertEqual(scan.phase_from_labels(["factory:ready-to-merge",
                                                  "factory:review-recheck"]), "await-merge")
        self.assertEqual(scan.phase_from_labels(["factory:working-review-recheck"]),
                         "review-recheck-in-flight")
        self.assertEqual(scan.phase_from_labels(["factory:working-review-recheck",
                                                 "factory:ready-to-merge"]),
                         "review-recheck-in-flight")
        self.assertEqual(scan.stage_from_phase("review-recheck-in-flight"), "review-recheck")
        self.assertFalse(hasattr(scan, "REVIEW_RECHECK"))   # no code holds that label
        self.assertEqual(scan.phase_from_labels(["factory:coding"]), "coding")
        self.assertEqual(scan.phase_from_labels(["factory:spec"]), "spec")
        self.assertEqual(scan.phase_from_labels(["factory:spec-approval"]),
                         "await-spec-approval")
        self.assertEqual(scan.phase_from_labels(["factory:queued"]), "queued")
        self.assertEqual(scan.phase_from_labels([]), "untracked")

    # --- spec S1/S4/S9: the merge action becomes reachable -------------------------------
    def test_owner_approve_merge_emits_merge_action(self):
        self.stub_gh([issue_item(1, BUILD + ["factory:approve-merge"])],
                     events=[{"event": "labeled", "label": {"name": "factory:approve-merge"},
                              "actor": {"login": "Aethen22"}, "created_at": "2026-12-24T00:00:00Z"}])
        scan.issue_events_actor_label = lambda *a, **k: True
        lines, work = scan.scan_issues(CFG_M, [REPO], {})
        self.assertEqual(lines, [f"{KEY} await-merge approve-merge->merge"])
        self.assertEqual(len(work), 1)
        self.assertEqual(work[0]["action"], "approve-merge->merge")

    def test_non_owner_actor_no_merge_action(self):
        self.stub_gh([issue_item(1, BUILD + ["factory:approve-merge"])],
                     events=[{"event": "labeled", "label": {"name": "factory:approve-merge"},
                              "actor": {"login": "SomeoneElse"}}])
        scan.issue_events_actor_label = lambda repo, num, want, owner, comments: False
        lines, work = scan.scan_issues(CFG_M, [REPO], {})
        self.assertEqual(lines, [f"{KEY} await-merge none"])
        self.assertEqual(work, [])

    def test_bot_comment_quote_never_approves(self):
        # Restore the REAL gate_comment: stub_gh replaced it, and this test is about the marker.
        scan.gate_comment = self.orig["gate_comment"]
        self.stub_gh([issue_item(1, BUILD)],
                     comments=[{"user": {"login": "Aethen22"},
                                "body": "Merge report quoting the phrase: factory: approve merge\n"
                                        "<!-- factory-bot -->",
                                "created_at": "2026-12-24T00:00:00Z"}])
        scan.gate_comment = self.orig["gate_comment"]
        lines, work = scan.scan_issues(CFG_M, [REPO], {})
        self.assertEqual(lines, [f"{KEY} await-merge none"])
        self.assertEqual(work, [])
        self.assertIsNone(scan.gate_comment(REPO, 1, "aethen22",
                                            {"merge": "factory: approve merge"}, ""))

    def test_owner_comment_approves_merge(self):
        self.stub_gh([issue_item(1, BUILD)],
                     comments=[{"user": {"login": "Aethen22"},
                                "body": "factory: approve merge\n",
                                "created_at": "2026-12-24T00:00:00Z"}])
        scan.gate_comment = self.orig["gate_comment"]   # restore AFTER stub_gh pins it
        lines, work = scan.scan_issues(CFG_M, [REPO], {})
        self.assertEqual(lines, [f"{KEY} await-merge approve-merge->merge"])

    # --- spec S4: paginated events ---------------------------------------------------------
    def test_events_paginated_covers_second_page(self):
        # Timestamps are required: an unlabeled-event signal with no parsable timestamp cannot
        # be ordered against a bot comment and is never trusted (#7, same rule as merge_gate).
        page1 = json.dumps([{"event": "labeled", "label": {"name": "factory:review"},
                             "actor": {"login": "Aethen22"},
                             "created_at": "2026-12-24T00:00:00Z"}])
        page2 = json.dumps([{"event": "labeled", "label": {"name": "factory:approve-merge"},
                             "actor": {"login": "Aethen22"},
                             "created_at": "2026-12-24T01:00:00Z"}])

        def fake_run(args, timeout=60):
            self.gh_calls.append(list(args))
            return True, page1 + "\n" + page2      # gh api --paginate concatenates documents

        scan.run = fake_run
        scan.issue_events_actor_label = self.orig["issue_events_actor_label"]  # un-pin stub_gh
        self.assertTrue(scan.issue_events_actor_label(REPO, 1, "factory:approve-merge", "aethen22"))
        self.assertIn("--paginate", self.gh_calls[0])

    def test_events_second_page_non_owner_stays_false(self):
        page1 = json.dumps([{"event": "labeled", "label": {"name": "factory:review"},
                             "actor": {"login": "Bot"}}])
        page2 = json.dumps([{"event": "labeled", "label": {"name": "factory:approve-merge"},
                             "actor": {"login": "SomeoneElse"}}])
        scan.run = lambda args, timeout=60: (True, page1 + "\n" + page2)
        scan.issue_events_actor_label = self.orig["issue_events_actor_label"]  # un-pin stub_gh
        self.assertFalse(scan.issue_events_actor_label(REPO, 1, "factory:approve-merge", "aethen22"))

    def test_digest_bytes_stable_after_precedence_change(self):
        self.stub_gh([issue_item(1, BUILD)])
        led = {}
        a, _ = scan.scan_issues(CFG_M, [REPO], led)
        b, _ = scan.scan_issues(CFG_M, [REPO], led)
        self.assertEqual("\n".join(sorted(a)), "\n".join(sorted(b)))
        joined = "\n".join(a)
        self.assertEqual(joined, f"{KEY} await-merge none")
        for bad in ("attempt", "pid", "worktree", "/runs/"):
            self.assertNotIn(bad, joined)

    # --- spec S3/S5/S6: merge path ---------------------------------------------------------
    def test_merge_refused_leaves_labels_and_posts_evidence(self):
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)],
                     events=[{"event": "labeled", "label": {"name": "factory:approve-merge"},
                              "actor": {"login": "Aethen22"}, "created_at": "2026-12-24T09:00:00Z"}],
                     prs=[{"number": 7, "headRefName": "factory-software-factory-1"}],
                     checks=(False, "no checks reported on the 'factory-software-factory-1' branch"),
                     merge=(False, "gh pr merge is not allowed in cron approval mode"))
        led = {KEY: review_entry(phase="await-merge", ready_head=HEAD)}
        ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), led)
        self.assertFalse(ok)
        self.assertIn("refused", msg)
        comments = [c for c in self.gh_calls if "comment" in c]
        self.assertEqual(len(comments), 1)
        self.assertIn("--body-file", comments[0])
        body = open(comments[0][-1], encoding="utf-8").read()
        self.assertTrue(body.endswith("<!-- factory-bot -->"))
        self.assertIn("PR #7", body)
        self.assertIn("checks=none-reported", body)
        self.assertNotIn("--remove-label", " ".join(" ".join(c) for c in self.gh_calls))
        self.assertEqual(self.label_adds, [])          # no factory:done, no factory:review removal
        blocked = [l for l in self.logs if l.get("kind") == "merge"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["status"], "blocked")
        self.assertIn("checks=none-reported", blocked[0]["note"])

    def test_merge_refused_when_bot_comment_postdates_approval(self):
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)],
                     events=[{"event": "labeled", "label": {"name": "factory:approve-merge"},
                              "actor": {"login": "Aethen22"}, "created_at": "2026-12-24T09:00:00Z"}],
                     comments=[{"user": {"login": "Aethen22"},
                                "body": "worker report\n<!-- factory-bot -->",
                                "created_at": "2026-12-24T10:00:00Z"}])
        led = {KEY: {"phase": "await-merge", "branch": "factory-software-factory-1"}}
        ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), led)
        self.assertFalse(ok)
        self.assertEqual(msg, "bot comment postdates the approval")
        self.assertNotIn("pr merge", " ".join(" ".join(c) for c in self.gh_calls))

    def test_merge_ok_adds_done_before_removing_stage_labels(self):
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)],
                     events=[{"event": "labeled", "label": {"name": "factory:approve-merge"},
                              "actor": {"login": "Aethen22"}, "created_at": "2026-12-24T09:00:00Z"}],
                     prs=[{"number": 7, "headRefName": "factory-software-factory-1"}],
                     checks=(False, "no checks reported on the 'factory-software-factory-1' branch"),
                     merge=(True, ""))
        led = {KEY: review_entry(phase="await-merge", ready_head=HEAD)}
        ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), led)
        self.assertTrue(ok, msg)
        self.assertIn("checks=none-reported", msg)
        self.assertIn("card=none", msg)
        self.assertIn("sha=", msg)                      # #13 F4: the log line names the sha
        seq = [" ".join(c) for c in self.gh_calls]
        i_merge = next(i for i, s in enumerate(seq) if "pr merge" in s)
        i_close = next(i for i, s in enumerate(seq) if "issue close" in s)
        i_done = next(i for i, s in enumerate(seq)
                      if "--add-label" in s and "factory:done" in s)
        i_remove = next(i for i, s in enumerate(seq) if "--remove-label" in s)
        self.assertLess(i_merge, i_close)
        self.assertLess(i_close, i_done)               # s3 step 4 close, step 5 done
        self.assertLess(i_done, i_remove)              # s3 steps 5/6: done FIRST, never swapped
        self.assertEqual(self.label_adds, ["factory:done"])
        self.assertEqual(led[KEY]["phase"], "terminal")
        self.assertTrue(led[KEY]["merge_sha"])         # s7: the sha stays in the ledger
        after = ([l for l in labels if l not in ("factory:review", "factory:ready-to-merge")]
                 + self.label_adds)                  # factory:done added, stage labels removed
        self.assertEqual(scan.phase_from_labels(after), "terminal")
        oks = [l for l in self.logs if l.get("kind") == "merge"]
        self.assertEqual(oks[0]["status"], "ok")
        self.assertIn("sha=", oks[0]["note"])

    def test_merge_retry_completes_teardown_when_pr_already_merged(self):
        # #13 F1: a merge that succeeded but whose confirmation/close failed must still be
        # torn down on the next tick. An open-only PR lookup would report "no open PR".
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)],
                     events=[{"event": "labeled", "label": {"name": "factory:approve-merge"},
                              "actor": {"login": "Aethen22"}, "created_at": "2026-12-24T09:00:00Z"}],
                     prs=[{"number": 7, "state": "MERGED",
                           "headRefName": "factory-software-factory-1"}],
                     checks=(False, "no checks reported on the 'factory-software-factory-1' branch"))
        led = {KEY: {"phase": "await-merge", "branch": "factory-software-factory-1"}}
        ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), led)
        self.assertTrue(ok, msg)
        self.assertIn("already-merged", msg)
        seq = [" ".join(c) for c in self.gh_calls]
        self.assertNotIn("pr merge", seq)                # no second merge write
        self.assertIn("--state all", " ".join(seq))      # lookup no longer filters to open PRs
        self.assertEqual(self.label_adds, ["factory:done"])
        self.assertEqual(led[KEY]["phase"], "terminal")
        oks = [l for l in self.logs if l.get("kind") == "merge"]
        self.assertEqual([l["status"] for l in oks], ["ok"])

    def test_merge_refused_when_approval_signal_has_no_timestamp(self):
        # #13 F2: an approval whose timestamp cannot be parsed cannot be ordered against a
        # later bot comment, so it must not be trusted.
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)],
                     events=[{"event": "labeled", "label": {"name": "factory:approve-merge"},
                              "actor": {"login": "Aethen22"}}],
                     comments=[{"user": {"login": "Aethen22"},
                                "body": "worker report\n<!-- factory-bot -->"}],
                     prs=[{"number": 7, "headRefName": "factory-software-factory-1"}])
        led = {KEY: {"phase": "await-merge", "branch": "factory-software-factory-1"}}
        ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), led)
        self.assertFalse(ok)
        self.assertEqual(msg, "approval signal has no timestamp; ordering unverifiable")
        self.assertNotIn("pr merge", " ".join(" ".join(c) for c in self.gh_calls))
        self.assertEqual(self.label_adds, [])

    def test_merge_gate_uses_updated_at_when_created_at_is_unparsable(self):
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)],
                     events=[{"event": "labeled", "label": {"name": "factory:approve-merge"},
                              "actor": {"login": "Aethen22"}, "created_at": "not-a-date",
                              "updated_at": "2026-12-24T09:00:00Z"}],
                     prs=[{"number": 7, "headRefName": "factory-software-factory-1"}])
        gok, reason = scan.merge_gate(CFG_M, REPO, 1, labels, "aethen22")
        self.assertTrue(gok, reason)
        self.assertIn("approve-merge label", reason)

    def test_merge_blocks_on_open_threads(self):
        labels = BUILD + ["factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)],
                     events=[{"event": "labeled", "label": {"name": "factory:approve-merge"},
                              "actor": {"login": "Aethen22"}, "created_at": "2026-12-24T09:00:00Z"}],
                     prs=[{"number": 7, "headRefName": "factory-software-factory-1"}],
                     # #20: threads come from gh api repos/<repo>/pulls/<pr>/comments, not
                     # gh pr view --json reviewThreads (GraphQL-only, unsupported by gh REST).
                     # Same scenario, fed through the read the code now performs.
                     comments=[{"id": 11, "path": "scripts/factory-scan.py",
                                "line": 10, "body": "open finding",
                                "in_reply_to_id": None}])
        led = {KEY: review_entry(phase="await-merge", ready_head=HEAD)}
        ok, msg = scan.merge_stage(CFG_M, self.merge_item(labels), led)
        self.assertFalse(ok)
        self.assertIn("open review threads", msg)
        self.assertNotIn("pr merge", " ".join(" ".join(c) for c in self.gh_calls))
        self.assertEqual([l["status"] for l in self.logs if l.get("kind") == "merge"], ["escalated"])


if __name__ == "__main__":
    unittest.main()
