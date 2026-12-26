#!/usr/bin/env python3
"""Label-lifecycle tests for scripts/factory-scan.py (issue #23 C1-C7).

Covers the porcelain removal primitive, consumed-approval pruning that only fires after the
transition's write succeeded, superseded-label pruning with config keep_labels + prefix rules,
the tick-owned factory:ready-to-merge gate, the review-recheck stage with an independent
counter and a per-thread rebuttal budget, and the closed-issue ledger purge that never reaches
the digest.

Stub gh fixtures use ONLY fields real gh supports (`mergeable`, `mergeStateStatus`, `state`,
`mergeCommit`) and assert the COMMAND SHAPE as well as the parsed value - `reviewThreads` is
GraphQL-only and is exactly the #20 defect, so it never appears here. No network, no children:
run(), subprocess.Popen, probe_pid and the gate helpers are stubbed.
"""
import importlib.util
import os
import subprocess
import tempfile
import unittest

from tests.test_worker_lifecycle import CFG, KEY, REPO, _StubSubprocess, issue_item, offline_skills
from tests.test_factory_scan_merge import OPEN, POLICY, SHA

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("factory_scan",
                                              os.path.join(ROOT, "scripts", "factory-scan.py"))
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)

CFG_L = {**CFG,
         "approve_labels": {"triage": "factory:approve-triage",
                            "spec": "factory:approve-spec",
                            "merge": "factory:approve-merge"},
         "approve_comments": {"kickoff": "I accept this, software factory start working",
                             "triage": "factory: approve triage",
                             "spec": "factory: approve spec",
                             "merge": "factory: approve merge"},
         "working_labels": {"triage": "factory:working-triage", "spec": "factory:working-spec",
                           "coding": "factory:working-coding", "review": "factory:working-review",
                           "adversary": "factory:working-adversary",
                           "review-recheck": "factory:working-review-recheck"},
         "max_review_turns": 3,
         "keep_labels": ["enhancement", "bugfix", "factory:done", "factory:blocked",
                         "factory:escalated"]}
BUILD = ["bugfix", "factory:review"]
BRANCH = "factory-software-factory-1"
REVIEW_RUN = {"phase": "review", "branch": BRANCH, "adversary_attempt": 1,
              "run_started_at": "2020-01-01T00:00:00Z"}
PR = [OPEN]
GATE_EV = [{"event": "labeled", "label": {"name": "factory:approve-merge"},
            "actor": {"login": "Aethen22"}, "created_at": "2026-12-24T09:00:00Z"}]


class LabelLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="factory-label-lifecycle-")
        offline_skills(self, scan, self.tmp)
        # A real git repo: transitions now spawn workers, and a spawn needs a worktree (#6).
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "scripts"))
        with open(os.path.join(self.repo, "scripts", "alpha.py"), "w", encoding="utf-8") as fh:
            fh.write("merged\n")
        for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                     ["-c", "user.email=t@example.com", "-c", "user.name=t",
                      "commit", "-q", "-m", "base"]):
            subprocess.run(["git", "-C", self.repo, *args], capture_output=True)
        self.orig = {}
        for name in ("REPO_ROOT", "STATE", "RUNS", "PROGRESS", "LEDGER", "subprocess", "run",
                     "gate_comment", "issue_events_actor_label", "add_label", "remove_label",
                     "remove_labels", "log_progress", "graphql", "probe_pid",
                     "resolve_locations", "repo_list", "load_ledger", "save_ledger",
                     "scan_issues", "scan_projects", "main"):
            self.orig[name] = getattr(scan, name)
        scan.REPO_ROOT = self.repo
        scan.STATE = os.path.join(self.tmp, "state")
        scan.RUNS = os.path.join(self.tmp, "runs")
        scan.PROGRESS = os.path.join(self.tmp, "progress.jsonl")
        scan.LEDGER = os.path.join(self.tmp, "ledger.json")
        self.logs, self.gh_calls, self.label_adds, self.popen_calls = [], [], [], []
        scan.subprocess = _StubSubprocess(subprocess, self.popen_calls)
        scan.log_progress = lambda ev: self.logs.append(ev)
        scan.graphql = lambda *a, **k: (False, "no projects token in .env (GH_PROJECTS_TOKEN)")
        self.stub_gh([issue_item(1, ["factory:queued"])])

    def tearDown(self):
        for name, value in self.orig.items():
            setattr(scan, name, value)

    def stub_gh(self, issues=None, comments=None, events=None, prs=None, thread_read=None,
                mergeable=None, state=None, merge=None, checks=None, closed=None,
                issue_labels=None):
        """Fake gh. /pulls/<pr>/comments is matched before the generic /comments branch, and
        nothing here fakes reviewThreads or mergeCommitSha (#20)."""
        self.thread_read = thread_read if thread_read is not None else (True, [])
        self.mergeable = mergeable if mergeable is not None else {
            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}

        def fake_run(args, timeout=60):
            self.gh_calls.append(list(args))
            joined = " ".join(args)
            if "api" in joined and "/pulls/" in joined and "/comments" in joined:
                return self.thread_read
            if "/pulls/" in joined and "/reviews" in joined:
                return True, [{"submitted_at": "2020-01-01T00:00:00Z", "state": "COMMENTED",
                               "body": "Factory findings:\n" + scan.BOT_MARKER}]
            if "issues?state=closed" in joined:
                return True, (closed if closed is not None else [])
            if "api" in joined and "/events" in joined:
                return True, (events if events is not None else [])
            if "api" in joined and "/comments" in joined:
                return True, (comments if comments is not None else [])
            if "api" in joined and "[.labels[].name]" in joined:
                return True, (issue_labels if issue_labels is not None else [])
            if "repo view" in joined:
                return True, POLICY
            if "pr view" in joined and args[-1] == scan.PR_FIELDS:
                return True, OPEN
            if "pr view" in joined and "mergeable,mergeStateStatus" in joined:
                if isinstance(self.mergeable, tuple):
                    return self.mergeable
                return True, self.mergeable
            if "pr view" in joined and "mergeCommit" in joined:
                return True, {"mergeCommit": {"oid": SHA}}
            if "pr view" in joined and "state" in joined:
                return True, {"state": state if state is not None else "MERGED"}
            if "pr checks" in joined:
                return checks if checks is not None else (
                    False, "no checks reported on the 'factory-software-factory-1' branch")
            if "pr merge" in joined:
                return merge if merge is not None else (True, "")
            if "pr list" in joined:
                return True, (prs if prs is not None else PR)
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

    def removals(self):
        return [c for c in self.gh_calls if "--remove-label" in c]

    def footer(self, name):
        path = os.path.join(scan.RUNS, name)
        os.makedirs(scan.RUNS, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("worker output\n\nResume this session\nSession: x\n")
        return path

    def drive_main(self, led, work, lines=None):
        """Run scan.main() against stubbed locations so the tick's transition handling,
        pruning and purge ordering are exercised end to end."""
        scan.resolve_locations = lambda: (CFG_L, [])
        scan.repo_list = lambda cfg: ([REPO], [])
        scan.load_ledger = lambda: led
        saved = {}
        scan.save_ledger = lambda value: saved.update(value)
        scan.scan_issues = lambda cfg, repos, state: (lines or [], work)
        scan.scan_projects = lambda cfg, state: ([], [])
        scan.main()
        return saved

    def merge_item(self, labels):
        return {"key": KEY, "repo": REPO, "number": 1, "phase": "await-merge",
                "action": "approve-merge->merge", "approved": {"merge": True},
                "signal": None, "labels": labels}

    def transition_item(self, action, stage, prune, labels):
        return {"key": KEY, "repo": REPO, "number": 1, "phase": "pre-transition",
                "action": action, "approved": {}, "signal": None, "labels": labels,
                "stage": stage, "prune": prune, "thread_ids": None}

    # --- 10. C1: the removal primitive is porcelain -------------------------------------
    def test_remove_label_is_porcelain(self):
        self.stub_gh([])
        self.assertTrue(scan.remove_label(REPO, 1, "factory:queued")[0])
        self.assertIn(["gh", "issue", "edit", "1", "--repo", REPO,
                       "--remove-label", "factory:queued"], self.gh_calls)
        # Batch variant: ONE gh issue edit, repeated --remove-label flags.
        self.assertTrue(scan.remove_labels(REPO, 1, ["factory:triage",
                                                    "factory:approve-triage"])[0])
        self.assertIn(["gh", "issue", "edit", "1", "--repo", REPO, "--remove-label",
                       "factory:triage", "--remove-label", "factory:approve-triage"],
                      self.gh_calls)
        for c in self.calls_text():
            self.assertNotIn("gh api", c)              # no raw REST label write (#23 C1)
        self.assertEqual(scan.remove_labels(REPO, 1, []), (True, "nothing to remove"))
        self.stub_gh([])                               # nothing else was written
        self.assertEqual(len(self.removals()), 2)

    # --- 1/2. C2: a consumed approval is pruned only after the spawn succeeded ----------
    def test_approve_triage_pruned_only_after_spawn_ok(self):
        labels = ["bugfix", "complexity-medium", "factory:awaiting-approval",
                  "factory:triage", "factory:approve-triage"]
        item = self.transition_item("approve-triage->spec", "spec",
                                    scan.PRUNE_ON_APPROVE_TRIAGE, labels)
        saved = self.drive_main({}, [item])
        self.assertEqual(len(self.popen_calls), 1)
        self.assertEqual(self.label_adds, ["factory:working-spec"])   # lock before the pid
        self.assertEqual(self.removals(), [["gh", "issue", "edit", "1", "--repo", REPO,
                                            "--remove-label", "factory:awaiting-approval",
                                            "--remove-label", "factory:triage",
                                            "--remove-label", "factory:approve-triage"]])
        self.assertEqual(saved[KEY]["phase"], "spec-in-flight")
        self.assertEqual(saved[KEY]["lock"], "factory:working-spec")
        self.assertEqual(saved[KEY]["labels_pruned"], scan.PRUNE_ON_APPROVE_TRIAGE)
        self.assertEqual(saved[KEY]["spec_attempt"], 1)

    def test_approve_triage_not_pruned_after_spawn_fail(self):
        scan.REPO_ROOT = self.tmp                    # not a git repo -> worktree unavailable
        labels = ["bugfix", "complexity-medium", "factory:awaiting-approval",
                  "factory:triage", "factory:approve-triage"]
        item = self.transition_item("approve-triage->spec", "spec",
                                    scan.PRUNE_ON_APPROVE_TRIAGE, labels)
        self.drive_main({}, [item])
        self.assertEqual(self.popen_calls, [])
        # Nothing consumed: the gate labels stay, and only the lock we added is rolled back.
        self.assertEqual(self.removals(), [["gh", "issue", "edit", "1", "--repo", REPO,
                                           "--remove-label", "factory:working-spec"]])
        self.assertNotIn("factory:approve-triage", " ".join(self.calls_text()))
        fails = [l for l in self.logs if l.get("kind") == "worktree"]
        self.assertEqual([l["status"] for l in fails], ["fail"])

    def test_approve_spec_pruned_only_after_coding_spawn_ok(self):
        labels = ["enhancement", "complexity-high", "factory:spec-approval", "factory:spec",
                  "factory:approve-spec"]
        item = self.transition_item("approve-spec->coding", "coding",
                                    scan.PRUNE_ON_APPROVE_SPEC, labels)
        saved = self.drive_main({}, [item])
        self.assertEqual(len(self.popen_calls), 1)
        self.assertEqual(self.removals(), [["gh", "issue", "edit", "1", "--repo", REPO,
                                            "--remove-label", "factory:spec-approval",
                                            "--remove-label", "factory:spec",
                                            "--remove-label", "factory:approve-spec"]])
        self.assertEqual(saved[KEY]["coding_attempt"], 1)
        self.assertNotIn("complexity-high", " ".join(self.calls_text()))   # prefix kept (#23 C3)

    # --- 3. C2 + #13 s3: approve-merge is consumed only inside the confirmed block ------
    def test_approve_merge_pruned_only_after_state_merged(self):
        labels = BUILD + ["factory:ready-to-merge", "factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)], events=GATE_EV, thread_read=(True, []),
                     mergeable={"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"})
        scan.issue_events_actor_label = self.orig["issue_events_actor_label"]
        led = {KEY: {"phase": "await-merge", "branch": BRANCH}}
        ok, msg = scan.merge_stage(CFG_L, self.merge_item(labels), led)
        self.assertTrue(ok, msg)
        seq = self.calls_text()
        i_done = next(i for i, s in enumerate(seq)
                      if "--add-label" in s and "factory:done" in s)
        i_remove = next(i for i, s in enumerate(seq) if "--remove-label" in s)
        self.assertLess(i_done, i_remove)            # done FIRST, teardown after (#13 s3)
        self.assertIn("factory:review", seq[i_remove])
        self.assertIn("factory:ready-to-merge", seq[i_remove])
        self.assertIn("factory:approve-merge", seq[i_remove])   # consumed at MERGED (#23 C2)
        self.assertEqual(len(self.removals()), 1)    # one write, not three
        self.assertEqual(self.label_adds, ["factory:done"])
        self.assertEqual(led[KEY]["phase"], "terminal")
        self.assertEqual(led[KEY]["merge_sha"], SHA)

    def test_refused_merge_write_keeps_labels_retryable(self):
        labels = BUILD + ["factory:ready-to-merge", "factory:approve-merge"]
        self.stub_gh([issue_item(1, labels)], events=GATE_EV, thread_read=(True, []),
                     merge=(False, "gh pr merge is not allowed in cron approval mode"))
        scan.issue_events_actor_label = self.orig["issue_events_actor_label"]
        led = {KEY: {"phase": "await-merge", "branch": BRANCH}}
        ok, msg = scan.merge_stage(CFG_L, self.merge_item(labels), led)
        self.assertFalse(ok)
        self.assertIn("refused", msg)
        self.assertEqual(self.removals(), [])         # review/ready-to-merge/approve-merge stay
        self.assertEqual(self.label_adds, [])         # no factory:done
        self.assertEqual(scan.phase_from_labels(labels), "await-merge")   # still retryable
        self.assertNotIn("--add-label", " ".join(self.calls_text()))
        self.assertEqual([l["status"] for l in self.logs if l.get("kind") == "merge"], ["blocked"])

    # --- 4. #7 guard survives a prune: gate truth comes from events/comments ------------
    def test_gate_still_verifies_from_events_after_prune(self):
        labels = BUILD + ["factory:ready-to-merge"]     # factory:approve-merge already pruned
        self.stub_gh([issue_item(1, labels)], events=GATE_EV,
                     comments=[{"user": {"login": "Aethen22"},
                                "body": "factory: approve merge\n",
                                "created_at": "2026-12-24T09:30:00Z"}])
        scan.gate_comment = self.orig["gate_comment"]   # restore AFTER the pin in stub_gh
        gok, reason = scan.merge_gate(CFG_L, REPO, 1, labels, "aethen22")
        self.assertTrue(gok, reason)
        self.assertIn("approve-merge comment", reason)  # label path gone, comment path holds
        # A bot-marked comment postdating the approval is never an approval (#7).
        self.stub_gh([issue_item(1, labels)], events=GATE_EV,
                     comments=[{"user": {"login": "Aethen22"},
                                "body": "factory: approve merge\n",
                                "created_at": "2026-12-24T09:30:00Z"},
                               {"user": {"login": "Aethen22"},
                                "body": "worker report\n<!-- factory-bot -->",
                                "created_at": "2026-12-24T10:00:00Z"}])
        scan.gate_comment = self.orig["gate_comment"]
        gok, msg = scan.merge_gate(CFG_L, REPO, 1, labels, "aethen22")
        self.assertFalse(gok)
        self.assertEqual(msg, "bot comment postdates the approval")

    # --- 5. C3: superseded labels drop, protected labels never drop ---------------------
    def test_superseded_labels_dropped_on_transition(self):
        item = {"key": KEY, "repo": REPO, "number": 1, "stage": "spec",
                "labels": ["bugfix", "complexity-medium", "factory:done", "factory:escalated",
                           "factory:working-spec", "factory:triage",
                           "factory:awaiting-approval", "factory:approve-triage"],
                "prune": scan.PRUNE_ON_APPROVE_TRIAGE + ["factory:done", "factory:escalated",
                                                          "complexity-medium", "bugfix",
                                                          "enhancement", "factory:working-spec"]}
        ok, msg = scan.prune_consumed(CFG_L, item, {})
        self.assertTrue(ok, msg)
        self.assertEqual(self.removals(), [["gh", "issue", "edit", "1", "--repo", REPO,
                                            "--remove-label", "factory:awaiting-approval",
                                            "--remove-label", "factory:triage",
                                            "--remove-label", "factory:approve-triage"]])
        # Kickoff drops the queue markers only; typology and complexity stay.
        self.assertEqual(scan.PRUNE_ON_KICKOFF, ["factory:queued", "factory:waiting-acceptance"])
        # keep_labels is config data: the inline flow list parses as one string.
        cfg_str = {**CFG_L,
                   "keep_labels": '["enhancement", "bugfix", "factory:done", "factory:blocked", "factory:escalated"]'}
        self.assertEqual(scan._keep_labels(cfg_str),
                         {"enhancement", "bugfix", "factory:done", "factory:blocked",
                          "factory:escalated"})
        self.assertTrue(scan._kept_label("complexity-high", cfg_str))
        self.assertTrue(scan._kept_label("factory:working-spec", cfg_str))
        self.assertFalse(scan._kept_label("factory:spec", cfg_str))
        # While the lock is held the phase is unchanged by a prune (lock wins).
        pre = ["factory:working-spec", "factory:triage", "factory:awaiting-approval",
               "factory:approve-triage"]
        post = ["factory:working-spec"]
        self.assertEqual(scan.phase_from_labels(pre), scan.phase_from_labels(post))
        self.assertEqual(scan.phase_from_labels(post), "spec-in-flight")

    def test_prune_failure_is_logged_and_never_in_the_digest(self):
        def failing_run(args, timeout=60):
            self.gh_calls.append(list(args))
            return False, "gh issue edit: HTTP 403"

        scan.run = failing_run
        item = {"key": KEY, "repo": REPO, "number": 1, "stage": "spec",
                "labels": ["factory:triage", "factory:approve-triage"],
                "prune": scan.PRUNE_ON_APPROVE_TRIAGE}
        ok, msg = scan.prune_consumed(CFG_L, item, {})
        self.assertFalse(ok)
        fails = [l for l in self.logs if l.get("kind") == "prune"]
        self.assertEqual([l["status"] for l in fails], ["fail", "fail"])   # one per label
        self.assertTrue(all(f["error"].startswith("remove ") for f in fails))
        self.assertNotIn("prune", " ".join(self.calls_text()).lower())

    # --- 6. C4: ready-to-merge needs clean mergeability AND a delivered adversary ------
    def test_ready_to_merge_requires_clean_and_adversary(self):
        entry = dict(REVIEW_RUN)
        self.stub_gh(thread_read=(True, []),
                    mergeable={"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"})
        rok, add, reason = scan.ready_to_merge(CFG_L, REPO, 1, BUILD, entry)
        self.assertTrue(rok)
        self.assertTrue(add, reason)
        self.assertIn("MERGEABLE/CLEAN", reason)
        self.assertIn(["gh", "pr", "view", "7", "--repo", REPO,
                       "--json", "mergeable,mergeStateStatus"], self.gh_calls)
        for c in self.calls_text():
            self.assertNotIn("reviewThreads", c)       # GraphQL-only field, #20
            self.assertNotIn("mergeCommitSha", c)

        self.stub_gh(thread_read=(True, []),
                    mergeable={"mergeable": "DIRTY", "mergeStateStatus": "BLOCKED"})
        rok, add, reason = scan.ready_to_merge(CFG_L, REPO, 1, BUILD, entry)
        self.assertTrue(rok)
        self.assertFalse(add)
        self.assertIn("DIRTY", reason)

        self.stub_gh(thread_read=(True, []),
                    mergeable={"mergeable": "MERGEABLE", "mergeStateStatus": "BLOCKED"})
        self.assertFalse(scan.ready_to_merge(CFG_L, REPO, 1, BUILD, entry)[1])

        self.stub_gh(thread_read=(True, [{"id": 101, "in_reply_to_id": None}]),
                    mergeable={"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"})
        rok, add, reason = scan.ready_to_merge(CFG_L, REPO, 1, BUILD, entry)
        self.assertTrue(rok)
        self.assertFalse(add)
        self.assertEqual(reason, "pr=7 findings unfixed: 101")

        # Adversary not delivered -> no label, and no failure reported (it is just early).
        self.stub_gh(thread_read=(True, []))
        rok, add, reason = scan.ready_to_merge(CFG_L, REPO, 1, BUILD, {"branch": BRANCH})
        self.assertTrue(rok)
        self.assertFalse(add)
        self.assertIn("adversary not delivered", reason)

        # Unreadable mergeability fails CLOSED and is logged, never guessed clean.
        self.stub_gh(thread_read=(True, []), mergeable=(False, "gh pr view: HTTP 500"))
        rok, add, reason = scan.ready_to_merge(CFG_L, REPO, 1, BUILD, entry)
        self.assertFalse(rok)
        self.assertFalse(add)
        fails = [l for l in self.logs if l.get("kind") == "ready-check"]
        self.assertEqual([l["status"] for l in fails], ["fail"])

    def test_scan_adds_ready_to_merge_once(self):
        self.stub_gh([issue_item(1, BUILD)], thread_read=(True, []),
                    mergeable={"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"})
        led = {KEY: dict(REVIEW_RUN)}
        lines, work = scan.scan_issues(CFG_L, [REPO], led)
        self.assertEqual(lines, [f"{KEY} review none"])       # digest says waiting, no action
        self.assertEqual(work, [])
        self.assertEqual(self.label_adds, ["factory:ready-to-merge"])
        # Second tick with the label present adds it never (single writer, once per transition).
        self.stub_gh([issue_item(1, BUILD + ["factory:ready-to-merge"])], thread_read=(True, []))
        lines, work = scan.scan_issues(CFG_L, [REPO], led)
        self.assertEqual(lines, [f"{KEY} await-merge none"])
        self.assertEqual(self.label_adds, ["factory:ready-to-merge"])
        # No PR read at all for queued/triage/spec items (bounded cost, #23 C4).
        self.gh_calls = []
        self.stub_gh([issue_item(2, ["bugfix", "factory:queued"])])
        lines, _ = scan.scan_issues(CFG_L, [REPO], {})
        self.assertEqual(lines, [f"{REPO}#2 queued start-triage"])
        self.assertTrue(all("pr list" not in c for c in self.calls_text()))
        self.assertTrue(all("pulls" not in c for c in self.calls_text()))

    def test_ready_to_merge_absent_when_mergeability_unreadable(self):
        self.stub_gh([issue_item(1, BUILD)], thread_read=(True, []),
                    mergeable=(False, "gh pr view: HTTP 500"))
        led = {KEY: dict(REVIEW_RUN)}
        lines, _ = scan.scan_issues(CFG_L, [REPO], led)
        self.assertEqual(lines, [f"{KEY} review none"])
        self.assertEqual(self.label_adds, [])
        self.assertEqual([l["status"] for l in self.logs if l.get("kind") == "ready-check"],
                         ["fail"])

    # --- 7. C5: independent recheck counter, multi-word stage never collapses ----------
    def test_recheck_spawned_when_adversary_defends(self):
        self.stub_gh([issue_item(1, BUILD)],
                    thread_read=(True, [{"id": 101, "in_reply_to_id": None,
                                         "path": "scripts/factory-scan.py", "line": 12,
                                         "body": "finding"},
                                        {"id": 102, "in_reply_to_id": 101, "body": "rebuttal"}]))
        led = {KEY: {**REVIEW_RUN, "review_attempt": 1}}
        lines, work = scan.scan_issues(CFG_L, [REPO], led)
        self.assertEqual(lines, [f"{KEY} review adversary-delivered->recheck-review"])
        self.assertEqual(work[0]["action"], "adversary-delivered->recheck-review")
        self.assertEqual(work[0]["stage"], "review-recheck")
        self.assertEqual(work[0]["thread_ids"], [101])        # replies fold into thread 101
        ok, msg = scan.spawn_stage_worker(CFG_L, work[0], led)
        self.assertTrue(ok, msg)
        self.assertEqual(scan.stage_from_phase("review-recheck-in-flight"), "review-recheck")
        self.assertEqual(scan.stage_from_action("adversary-delivered->recheck-review"),
                         "review-recheck")
        self.assertEqual(scan.stage_from_action("collect-review-recheck"), "review-recheck")
        self.assertEqual(scan.stage_from_action("orphan-review-recheck->respawn"),
                         "review-recheck")
        self.assertEqual(led[KEY]["lock"], "factory:working-review-recheck")
        self.assertEqual(led[KEY]["review_recheck_attempt"], 1)
        self.assertEqual(led[KEY]["review_attempt"], 1)       # counters stay independent
        self.assertEqual(scan.review_recheck_attempt(led[KEY]), 1)
        self.assertEqual(scan.next_attempt(led[KEY], "review-recheck"), 2)
        self.assertTrue(os.path.isfile(os.path.join(
            scan.STATE, "aethen22org-software-factory-1-review-recheck-1.prompt")))
        prompt = open(os.path.join(scan.STATE,
                                   "aethen22org-software-factory-1-review-recheck-1.prompt"),
                     encoding="utf-8").read()
        self.assertIn("stage review-recheck", prompt)
        self.assertIn("Never add factory:ready-to-merge", prompt)   # workers told, not only documented

    def test_recheck_counter_independent_of_review_attempt(self):
        led = {KEY: {"phase": "review-in-flight", "lock": "factory:working-review",
                     "stage": "review", "review_attempt": 3, "review_recheck_attempt": 1}}
        self.assertEqual(scan.next_attempt(led[KEY], "review-recheck"), 2)
        self.assertEqual(scan.next_attempt(led[KEY], "review"), 4)
        self.assertEqual(scan.review_recheck_attempt(led[KEY]), 1)
        item = self.transition_item("adversary-delivered->recheck-review", "review-recheck",
                                    [], BUILD)
        item["thread_ids"] = [101, 102]
        saved = self.drive_main(led, [item])
        self.assertEqual(saved[KEY]["review_recheck_attempt"], 2)
        self.assertEqual(saved[KEY]["review_attempt"], 3)      # a recheck never burns review turns
        self.assertEqual(saved[KEY]["finding_rounds"], {"101": 1, "102": 1})
        self.assertEqual(scan.stage_delivered(CFG_L, REPO, 1, "review-recheck", BUILD, {}), True)

    def test_same_finding_past_max_review_turns_escalates(self):
        self.stub_gh([issue_item(1, BUILD)],
                    thread_read=(True, [{"id": 101, "in_reply_to_id": None,
                                         "path": "scripts/factory-scan.py", "line": 12,
                                         "body": "re-raised finding"}]))
        led = {KEY: {**REVIEW_RUN, "finding_rounds": {"101": 4}}}  # limit is 3
        lines, _ = scan.scan_issues(CFG_L, [REPO], led)
        self.assertEqual(lines, [f"{KEY} review review-turns->escalated"])
        self.assertEqual(self.popen_calls, [])                 # no spawn past the budget
        self.assertEqual(self.label_adds, ["factory:escalated"])
        ping = [c for c in self.gh_calls if "comment" in c]
        self.assertEqual(len(ping), 1)
        self.assertIn("--body-file", ping[0])
        body = open(ping[0][-1], encoding="utf-8").read()
        self.assertTrue(body.endswith("<!-- factory-bot ping -->"))
        self.assertIn("101", body)
        self.assertIn("max_review_turns=3", body)
        esc = [l for l in self.logs if l.get("kind") == "review-turns"]
        self.assertEqual([l["status"] for l in esc], ["escalated"])
        # A fresh thread id keeps its own budget.
        self.assertEqual(scan.over_budget({"finding_rounds": {"101": 4}}, [101, 102], 3),
                         ["101"])

    # --- F1 (adversary, #23 C5): the rebuttal budget boundary is inclusive ------------
    def test_finding_at_exact_max_review_turns_escalates(self):
        self.stub_gh([issue_item(1, BUILD)],
                    thread_read=(True, [{"id": 101, "in_reply_to_id": None,
                                         "path": "scripts/factory-scan.py", "line": 12,
                                         "body": "re-raised finding"}]))
        # rounds are bumped at each spawn, so {"101": 3} means three rechecks already spent:
        # with `> limit` this still spawned a 4th recheck and escalated only at 4.
        led = {KEY: {**REVIEW_RUN, "finding_rounds": {"101": 3}}}
        lines, _work = scan.scan_issues(CFG_L, [REPO], led)
        self.assertEqual(lines, [f"{KEY} review review-turns->escalated"])
        self.assertEqual(self.popen_calls, [])
        self.assertEqual(self.label_adds, ["factory:escalated"])
        self.assertEqual(scan.over_budget({"finding_rounds": {"101": 3}}, [101], 3), ["101"])
        self.assertEqual(scan.over_budget({"finding_rounds": {"101": 2}}, [101], 3), [])
        # Two spent rounds still get the third recheck, and only then escalate.
        self.label_adds = []
        led2 = {KEY: {**REVIEW_RUN, "finding_rounds": {"101": 2}}}
        _l2, work2 = scan.scan_issues(CFG_L, [REPO], led2)
        self.assertEqual([w["action"] for w in work2],
                         ["adversary-delivered->recheck-review"])

    # --- F2 (adversary, #23): a transition spawn at the attempt cap terminalises --------
    def test_transition_attempt_cap_blocks_instead_of_refiring(self):
        labels = ["bugfix", "complexity-medium", "factory:awaiting-approval",
                  "factory:triage", "factory:approve-triage"]
        item = self.transition_item("approve-triage->spec", "spec",
                                    scan.PRUNE_ON_APPROVE_TRIAGE, labels)
        led = {KEY: {"phase": "await-triage-approval",
                     "spec_attempt": scan.MAX_STAGE_ATTEMPTS}}
        saved = self.drive_main(led, [item])
        self.assertEqual(self.popen_calls, [])            # no worker past the cap
        self.assertIn("factory:blocked", self.label_adds)  # visible to the daily review
        self.assertEqual(saved[KEY]["phase"], "blocked")
        self.assertIsNone(saved[KEY]["lock"])
        blocked = [l for l in self.logs if l.get("kind") == "stage" and l["status"] == "blocked"]
        self.assertEqual([l["stage"] for l in blocked], ["spec"])
        self.assertIn("attempt cap", blocked[0]["error"])
        # The lock we added is released; nothing consumed is pruned (#23 C2 stays intact).
        self.assertEqual(self.removals(), [["gh", "issue", "edit", "1", "--repo", REPO,
                                            "--remove-label", "factory:working-spec"]])
        self.assertFalse([c for c in self.removals() if "approve-triage" in " ".join(c)])
        # blocked reads as "terminal" in phase_from_labels, so the transition cannot re-fire
        # next tick: terminal items are neither queued nor actionable.
        self.assertEqual(scan.phase_from_labels(labels + ["factory:blocked"]), "terminal")
        self.assertNotIn("await-triage-approval",
                         scan.phase_from_labels(labels + ["factory:blocked"]))

    # --- F5 (adversary, #23 C1): a failed lock release is reported, never swallowed ----
    def test_lock_release_failure_is_reported_not_swallowed(self):
        scan.remove_label = lambda repo, num, label: (False, "gh issue edit refused")
        scan.remove_labels = lambda repo, num, labels: (False, "gh issue edit refused")
        led = {KEY: {"phase": "coding-in-flight", "lock": "factory:working-coding"}}
        stale = {"key": KEY, "repo": REPO, "number": 1, "phase": "coding-in-flight",
                 "action": "stale-coding->factory:blocked", "approved": {}, "signal": None,
                 "labels": ["bugfix", "factory:working-coding"], "stage": None}
        saved = self.drive_main(dict(led), [stale])
        prunes = [l for l in self.logs if l.get("kind") == "prune"]
        self.assertEqual([l["status"] for l in prunes], ["fail"])
        self.assertIn("release factory:working-coding", prunes[0]["error"])
        self.assertEqual(saved[KEY]["phase"], "blocked")
        self.logs = []
        cap = {"key": KEY, "repo": REPO, "number": 1, "phase": "coding-in-flight",
               "action": "cap-coding->factory:blocked", "approved": {}, "signal": None,
               "labels": ["bugfix", "factory:working-coding"], "stage": None}
        self.drive_main(dict(led), [cap])
        prunes = [l for l in self.logs if l.get("kind") == "prune"]
        self.assertEqual([l["status"] for l in prunes], ["fail"])
        self.assertIn("release factory:working-coding", prunes[0]["error"])
        self.logs = []
        scan._forge_escalate(CFG_L, KEY, REPO, 1, "triage", ["factory:approve-spec"], {}, {})
        kinds = [(l.get("kind"), l.get("status")) for l in self.logs]
        self.assertEqual(kinds.count(("prune", "fail")), 2)   # forged strip + lock release
        self.assertTrue(any("strip forged" in l.get("error", "") for l in self.logs))

    # --- 8. C5 + #13: ready-to-merge still outranks review-recheck ---------------------
    def test_ready_to_merge_outranks_review_recheck(self):
        self.assertEqual(scan.phase_from_labels(["bugfix", "factory:review-recheck",
                                                 "factory:ready-to-merge"]), "await-merge")
        # #23 adversary F3: factory:review-recheck has no writer, so it is not a phase - alone
        # it reads as untracked, and with factory:review present as review. The recheck stage is
        # carried by its lock only (#23 C5), which still beats ready-to-merge.
        self.assertEqual(scan.phase_from_labels(["factory:review-recheck"]), "untracked")
        self.assertEqual(scan.phase_from_labels(["factory:review-recheck",
                                                 "factory:review"]), "review")
        self.assertEqual(scan.phase_from_labels(["factory:working-review-recheck",
                                                 "factory:ready-to-merge"]),
                         "review-recheck-in-flight")
        self.assertEqual(scan.phase_from_labels(["factory:escalated",
                                                 "factory:review-recheck"]), "escalated")
        self.assertEqual(scan.phase_from_labels(["factory:done",
                                                 "factory:review-recheck"]), "terminal")

    # --- 9. C6: ledger purge for closed issues -----------------------------------------
    def test_ledger_purge_removes_closed_terminal(self):
        scan.probe_pid = lambda p: (scan.PROBE_DEAD, "stubbed dead")
        out = self.footer("purge.out")
        led = {KEY: {"phase": "terminal", "lock": None, "merge_sha": SHA, "pid": 4242,
                     "run_out": out, "stage": "merge"}}
        self.stub_gh([], closed=[{"number": 1, "state": "closed"}],
                    issue_labels=["bugfix", "factory:done"])
        closed = scan.closed_issue_numbers(CFG_L, [REPO], led)
        self.assertEqual(closed, {KEY: "closed"})
        self.assertIn(["gh", "api", "--paginate", f"repos/{REPO}/issues?state=closed",
                       "--jq", '[.[] | select(.pull_request == null) | {number, state}]'],
                      self.gh_calls)
        popped = scan.purge_closed(CFG_L, led, closed)
        self.assertEqual(popped, [KEY])
        self.assertNotIn(KEY, led)
        self.assertEqual([l["status"] for l in self.logs if l.get("kind") == "ledger-purge"],
                         ["ok"])

    def test_ledger_purge_skips_live_pid_and_lock(self):
        self.stub_gh([], closed=[{"number": 1, "state": "closed"}],
                    issue_labels=["bugfix", "factory:done"])
        base = {"phase": "terminal", "merge_sha": SHA, "pid": 4242}
        scan.probe_pid = lambda p: (scan.PROBE_ALIVE, "stubbed alive")
        self.assertEqual(scan.purge_closed(CFG_L, {KEY: dict(base)}, {KEY: "closed"}), [])
        scan.probe_pid = lambda p: (scan.PROBE_UNKNOWN, "stubbed unknown")
        self.assertEqual(scan.purge_closed(CFG_L, {KEY: dict(base)}, {KEY: "closed"}), [])
        scan.probe_pid = lambda p: (scan.PROBE_DEAD, "stubbed dead")
        # A lock (ledger or label) means a run is in flight: never purge.
        self.assertEqual(scan.purge_closed(CFG_L, {KEY: {**base, "lock": "factory:working-coding"}},
                                           {KEY: "closed"}), [])
        self.stub_gh([], closed=[{"number": 1, "state": "closed"}],
                    issue_labels=["bugfix", "factory:done", "factory:working-coding"])
        self.assertEqual(scan.purge_closed(CFG_L, {KEY: dict(base)}, {KEY: "closed"}), [])
        # await-merge and escalated stay re-findable; a terminal entry with merge_sha unset too.
        for entry in ({"phase": "await-merge", "merge_sha": SHA, "pid": 4242},
                     {"phase": "escalated", "pid": 4242},
                     {"phase": "terminal", "pid": 4242}):
            self.stub_gh([], closed=[{"number": 1, "state": "closed"}],
                        issue_labels=["bugfix", "factory:done"])
            self.assertEqual(scan.purge_closed(CFG_L, {KEY: entry}, {KEY: "closed"}), [])
        # duplicate_pid records are the gate owner's decision (#23 C6).
        self.stub_gh([], closed=[{"number": 1, "state": "closed"}],
                    issue_labels=["bugfix", "factory:done"])
        self.assertEqual(scan.purge_closed(CFG_L, {KEY: {**base, "duplicate_pid": 4300}},
                                           {KEY: "closed"}), [])
        # An unfinished run keeps its run_out and pid trail.
        unfinished = os.path.join(scan.RUNS, "unfinished.out")
        os.makedirs(scan.RUNS, exist_ok=True)
        with open(unfinished, "w", encoding="utf-8") as fh:
            fh.write("no session footer")
        self.assertEqual(scan.purge_closed(CFG_L, {KEY: {**base, "run_out": unfinished}},
                                           {KEY: "closed"}), [])

    def test_digest_byte_stable_across_purge(self):
        scan.probe_pid = lambda p: (scan.PROBE_DEAD, "stubbed dead")
        self.stub_gh([issue_item(1, ["bugfix", "factory:done"])],
                    closed=[{"number": 1, "state": "closed"}],
                    issue_labels=["bugfix", "factory:done"])
        led = {KEY: {"phase": "terminal", "merge_sha": SHA, "pid": 4242}}
        a, _ = scan.scan_issues(CFG_L, [REPO], led)
        b, _ = scan.scan_issues(CFG_L, [REPO], led)
        self.assertEqual("\n".join(sorted(a)), "\n".join(sorted(b)))
        popped = scan.purge_closed(CFG_L, led, scan.closed_issue_numbers(CFG_L, [REPO], led))
        self.assertEqual(popped, [KEY])
        c, _ = scan.scan_issues(CFG_L, [REPO], led)
        joined = "\n".join(sorted(c))
        self.assertEqual(joined, f"{KEY} terminal none")
        for bad in ("purge", "prune", "ready", "attempt", "pid", "worktree", "/runs/"):
            self.assertNotIn(bad, joined.lower())     # purge/prune never enter the digest

    def test_purge_runs_before_save_ledger(self):
        scan.probe_pid = lambda p: (scan.PROBE_DEAD, "stubbed dead")
        self.stub_gh([], closed=[{"number": 1, "state": "closed"}],
                    issue_labels=["bugfix", "factory:done"])
        other = "aethen22org/software-factory#2"
        led = {KEY: {"phase": "terminal", "merge_sha": SHA, "pid": 4242},
               other: {"phase": "coding-in-flight", "lock": "factory:working-coding",
                       "pid": 4300}}
        saved = self.drive_main(led, [])
        self.assertIn(other, saved)                   # survivors still written
        self.assertNotIn(KEY, saved)                  # popped entry is gone
        self.assertEqual([l["status"] for l in self.logs if l.get("kind") == "ledger-purge"],
                         ["ok"])
        # load/save round-trip of the purged dict is equal (#23 C7).
        scan.LEDGER = os.path.join(self.tmp, "ledger-roundtrip.json")
        scan.save_ledger = self.orig["save_ledger"]
        scan.load_ledger = self.orig["load_ledger"]
        scan.save_ledger(saved)
        self.assertEqual(scan.load_ledger(), saved)


if __name__ == "__main__":
    unittest.main()
