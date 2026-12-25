#!/usr/bin/env python3
"""Rerun gate tests for scripts/factory-scan.py (issue #31).

Covers spec §2.1-§2.4: one stage_from_action() that resolves rerun-<stage>, the scan's own
spawn path for a rerun, consumption of a rerun signal once the attempt it drove delivered
(fail-closed when the read is unusable), and the merge-gate precedence that keeps
approve-merge->merge reachable while reporting the conflict to the gate owner.

No network and no detached children: run(), subprocess.Popen and the gate helpers are
stubbed. Stub machinery is reused from tests/test_worker_lifecycle.py (CFG/REPO/KEY,
_StubSubprocess, issue_item), the same way tests/test_phase_precedence.py does.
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

CFG_R = {**CFG, "rerun_prefix": "factory: rerun",
         "approve_labels": {"merge": "factory:approve-merge"},
         "approve_comments": {"merge": "factory: approve merge"}}
BUILD = ["bugfix", "factory:review", "factory:ready-to-merge"]
BRANCH = "factory-software-factory-1"
MERGE_EVENT = [{"event": "labeled", "label": {"name": "factory:approve-merge"},
                "actor": {"login": "Aethen22"}, "created_at": "2026-12-24T09:00:00Z"}]


class RerunGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="factory-rerun-")
        # A real git repo fixture: spawn_stage_worker() refuses to spawn without a worktree,
        # so the spawn-path test needs a repo to build one from (issue #6).
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "scripts"))
        with open(os.path.join(self.repo, "scripts", "alpha.py"), "w", encoding="utf-8") as fh:
            fh.write("merged\n")
        for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                     ["-c", "user.email=t@example.com", "-c", "user.name=t",
                      "commit", "-q", "-m", "base"]):
            subprocess.run(["git", "-C", self.repo, *args], capture_output=True)
        self.orig = {}
        for name in ("REPO_ROOT", "STATE", "RUNS", "PROGRESS", "subprocess", "run",
                     "gate_comment", "issue_events_actor_label", "add_label",
                     "log_progress", "graphql"):
            self.orig[name] = getattr(scan, name)
        scan.REPO_ROOT = self.repo
        scan.STATE = os.path.join(self.tmp, "state")
        scan.RUNS = os.path.join(self.tmp, "runs")
        scan.PROGRESS = os.path.join(self.tmp, "progress.jsonl")
        self.logs, self.gh_calls, self.popen_calls = [], [], []
        scan.subprocess = _StubSubprocess(subprocess, self.popen_calls)
        scan.log_progress = lambda ev: self.logs.append(ev)
        scan.graphql = lambda *a, **k: (False, "no projects token")
        self.stub_gh([issue_item(1, ["bugfix", "factory:coding"])])

    def tearDown(self):
        for name, value in self.orig.items():
            setattr(scan, name, value)

    def stub_gh(self, issues=None, comments=None, prs=None, events=None, pr_fail=False):
        """Records every gh call; pr_fail makes the PR read unusable (fail-closed test)."""
        def fake_run(args, timeout=60):
            self.gh_calls.append(list(args))
            joined = " ".join(args)
            if pr_fail and "pr list" in joined:
                return False, "gh: network error"
            if "/events" in joined:
                return True, (events if events is not None else [])
            if "/comments" in joined:
                return True, (comments or [])
            if "pr list" in joined:
                return True, (prs or [])
            if "/issues" in joined:
                return True, (issues or [])
            return True, ""
        scan.run = fake_run
        scan.gate_comment = lambda *a, **k: getattr(self, "_sig", None)
        scan.issue_events_actor_label = lambda *a, **k: False
        scan.add_label = lambda *a, **k: (True, "")
        return fake_run

    def rerun_sig(self, stage="coding", scope="part 2 only", cid="C1"):
        # stub_gh pins gate_comment to whatever _sig holds, so test order doesn't matter:
        # a stubbed gh read must never erase the rerun signal, and vice versa.
        self._sig = (f"rerun:{stage}:{scope}", cid)

    # --- spec §2.1 C1: one definition, rerun-capable -------------------------------------
    def test_stage_from_action_is_defined_once(self):
        src = open(os.path.join(ROOT, "scripts", "factory-scan.py"), encoding="utf-8").read()
        self.assertEqual(src.count("def stage_from_action"), 1,
                         "a duplicate stage_from_action() re-appears: the later def wins at "
                         "import and silently drops prefixes (#31)")

    def test_resolution_table(self):
        self.assertEqual(scan.stage_from_action("rerun-coding"), "coding")
        self.assertEqual(scan.stage_from_action("rerun-triage"), "triage")
        self.assertEqual(scan.stage_from_action("rerun-review-recheck"), "review-recheck",
                         "splitting on '-' would read the multi-word stage as 'review' (#23 C5)")
        self.assertEqual(scan.stage_from_action("collect-coding"), "coding")
        self.assertEqual(scan.stage_from_action("cap-spec->factory:blocked"), "spec")
        self.assertEqual(scan.stage_from_action("stale-orphan-spec"), "spec")
        self.assertEqual(scan.stage_from_action("empty-review->respawn"), "review")
        self.assertEqual(scan.stage_from_action("approve-triage->spec"), "spec")
        self.assertEqual(scan.stage_from_action("none"), "")
        self.assertEqual(scan.stage_from_action("revise-triage"), "")

    # --- spec §2.1: the scan's own spawn path works for a rerun --------------------------
    def test_rerun_emits_action_and_spawns_next_attempt(self):
        self.rerun_sig()
        led = {}
        lines, work = scan.scan_issues(CFG_R, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding rerun-coding"])
        self.assertEqual(work[0]["action"], "rerun-coding")
        self.assertEqual(led[KEY]["rerun_signal_id"], "C1")
        self.assertEqual(led[KEY]["rerun_attempt"], 1)
        self.assertEqual(led[KEY]["scope"], "part 2 only")
        ok, msg = scan.spawn_stage_worker(CFG_R, work[0], led)
        self.assertTrue(ok, msg)
        self.assertNotEqual(msg, "no stage")
        self.assertEqual(msg, "spawned coding attempt 1 pid 4242")
        self.assertEqual(led[KEY]["coding_attempt"], 1)
        self.assertEqual(len(self.popen_calls), 1)

    def test_rerun_never_double_spawns_an_in_flight_stage(self):
        self.rerun_sig()
        led = {KEY: {"phase": "coding-in-flight", "lock": "factory:working-coding",
                     "stage": "coding", "pid": 999999,
                     "run_started_at": "2026-12-23T12:00:00+00:00"}}
        self.stub_gh([issue_item(1, ["bugfix", "factory:working-coding"])])
        lines, work = scan.scan_issues(CFG_R, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding-in-flight orphan-coding->respawn"])
        self.assertIsNone(led[KEY].get("rerun_signal_id"))

    def test_unknown_stage_is_not_a_command(self):
        self.rerun_sig(stage="merge")      # merge has no worker stage: gate_comment would drop it
        led = {}
        lines, _ = scan.scan_issues(CFG_R, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding none"])

    # --- spec §2.2 C2: consumption -------------------------------------------------------
    def test_delivered_rerun_is_consumed(self):
        led = {KEY: {"phase": "coding", "branch": BRANCH, "coding_attempt": 2,
                     "rerun_signal_id": "C1", "rerun_attempt": 2, "scope": "part 2 only"}}
        self.stub_gh([issue_item(1, ["bugfix", "factory:coding"])],
                     prs=[{"headRefName": BRANCH}])
        self.rerun_sig()
        lines, work = scan.scan_issues(CFG_R, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding none"])
        self.assertEqual(work, [])
        self.assertEqual(led[KEY]["scope"], "")     # stale scope dropped, not carried forward

    def test_unreadable_delivery_never_consumes(self):
        self.rerun_sig()
        led = {KEY: {"phase": "coding", "branch": BRANCH, "coding_attempt": 2,
                     "rerun_signal_id": "C1", "rerun_attempt": 2}}
        self.stub_gh([issue_item(1, ["bugfix", "factory:coding"])], pr_fail=True)
        lines, work = scan.scan_issues(CFG_R, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding rerun-coding"])
        # fail-closed: a gh hiccup must not spend the owner's forced attempt
        self.assertEqual(led[KEY]["rerun_attempt"], 3)
        self.assertTrue(work)

    def test_missing_pr_is_not_delivered(self):
        self.rerun_sig()
        led = {KEY: {"phase": "coding", "branch": BRANCH, "coding_attempt": 2,
                     "rerun_signal_id": "C1", "rerun_attempt": 2}}
        self.stub_gh([issue_item(1, ["bugfix", "factory:coding"])], prs=[])
        lines, _ = scan.scan_issues(CFG_R, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding rerun-coding"])

    def test_forced_attempt_that_never_ran_keeps_the_signal(self):
        self.rerun_sig()
        led = {KEY: {"phase": "coding", "branch": BRANCH, "coding_attempt": 1,
                     "rerun_signal_id": "C1", "rerun_attempt": 2}}
        self.stub_gh([issue_item(1, ["bugfix", "factory:coding"])],
                     prs=[{"headRefName": BRANCH}])
        lines, _ = scan.scan_issues(CFG_R, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding rerun-coding"])

    def test_newer_comment_is_a_fresh_signal(self):
        self.rerun_sig(cid="C2")
        led = {KEY: {"phase": "coding", "branch": BRANCH, "coding_attempt": 2,
                     "rerun_signal_id": "C1", "rerun_attempt": 2}}
        self.stub_gh([issue_item(1, ["bugfix", "factory:coding"])],
                     prs=[{"headRefName": BRANCH}])
        lines, _ = scan.scan_issues(CFG_R, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding rerun-coding"])
        self.assertEqual(led[KEY]["rerun_signal_id"], "C2")

    def test_spec_consumption_needs_a_bot_comment_after_the_run(self):
        led = {"rerun_signal_id": "C1", "rerun_attempt": 2, "spec_attempt": 2,
               "run_started_at": "2026-12-24T12:00:00+00:00"}
        self.stub_gh(comments=[{"body": "spec\n<!-- factory-bot -->",
                                "created_at": "2026-12-24T11:00:00Z"}])
        self.assertFalse(scan.rerun_consumed(CFG_R, REPO, 1, "spec", [], led, "C1"))
        self.stub_gh(comments=[{"body": "spec\n<!-- factory-bot -->",
                                "created_at": "2026-12-24T13:00:00Z"}])
        self.assertTrue(scan.rerun_consumed(CFG_R, REPO, 1, "spec", [], led, "C1"))
        led["run_started_at"] = "not-a-date"      # unverifiable ordering: never consumed
        self.assertFalse(scan.rerun_consumed(CFG_R, REPO, 1, "spec", [], led, "C1"))
        self.stub_gh(comments=[], pr_fail=False)
        scan.run = lambda args, timeout=60: (False, "gh api failed")
        self.assertIsNone(scan.rerun_delivered(CFG_R, REPO, 1, "spec", [], led))

    def test_triage_and_thread_stages(self):
        led = {"rerun_signal_id": "C1", "rerun_attempt": 1, "triage_attempt": 1}
        self.assertTrue(scan.rerun_delivered(CFG_R, REPO, 1, "triage",
                                             ["factory:awaiting-approval"], led))
        self.assertFalse(scan.rerun_delivered(CFG_R, REPO, 1, "triage", ["bugfix"], led))
        self.assertTrue(scan.rerun_delivered(CFG_R, REPO, 1, "review-recheck", [], led))

    # --- spec §2.3 C3: the merge gate outranks a standing rerun --------------------------
    def test_merge_gate_survives_a_standing_rerun(self):
        self.rerun_sig(scope="finish the split")
        self.stub_gh([issue_item(1, BUILD + ["factory:approve-merge"])], events=MERGE_EVENT)
        scan.issue_events_actor_label = lambda *a, **k: {"actor": "Aethen22",
                                                         "ts": "2026-12-24T09:00:00Z"}
        led = {KEY: {"phase": "await-merge", "branch": BRANCH}}
        lines, work = scan.scan_issues(CFG_R, [REPO], led)
        self.assertIn(f"{KEY} await-merge approve-merge->merge", lines)
        self.assertIn(f"{KEY} await-merge rerun-conflict coding", lines)
        self.assertEqual([w["action"] for w in work], ["approve-merge->merge"])
        self.assertNotIn("rerun-coding", lines)
        self.assertIsNone(led[KEY].get("rerun_attempt"))    # the rerun was not spent or forced
        # B1 (#31): a conflict must never write to the issue thread. A `<!-- factory-bot -->`
        # comment postdates the approve-merge `labeled` event, so the #7 guard would reject the
        # approval on the next tick and freeze the item in await-merge forever.
        comments = [c for c in self.gh_calls if "issue" in c and "comment" in c]
        self.assertEqual(comments, [], f"conflict posted a GitHub comment: {comments}")
        self.assertNotIn("factory:approve-merge",
                         " ".join(" ".join(c) for c in self.gh_calls))
        conflict = [l for l in self.logs if l.get("kind") == "rerun-conflict"]
        self.assertEqual(len(conflict), 1)
        self.assertEqual(conflict[0]["status"], "conflict")
        self.assertIsNone(led[KEY].get("rerun_conflict_reported"))

    def test_conflict_reports_in_digest_only_and_digest_is_stable(self):
        self.rerun_sig()
        self.stub_gh([issue_item(1, BUILD + ["factory:approve-merge"])], events=MERGE_EVENT)
        scan.issue_events_actor_label = lambda *a, **k: {"actor": "Aethen22",
                                                         "ts": "2026-12-24T09:00:00Z"}
        led = {KEY: {"phase": "await-merge", "branch": BRANCH}}
        a, _wa = scan.scan_issues(CFG_R, [REPO], led)
        b, _wb = scan.scan_issues(CFG_R, [REPO], led)
        self.assertEqual("\n".join(sorted(a)), "\n".join(sorted(b)))
        self.assertIn(f"{KEY} await-merge rerun-conflict coding", a)
        # zero GitHub writes in both ticks (#23 C6: the conflict stays visible without one)
        self.assertEqual([c for c in self.gh_calls if "issue" in c and "comment" in c], [])
        self.assertEqual(len([l for l in self.logs if l.get("kind") == "rerun-conflict"]), 2)

    # --- no gate loosening ---------------------------------------------------------------
    def test_rerun_path_writes_no_labels(self):
        self.rerun_sig()
        led = {}
        lines, work = scan.scan_issues(CFG_R, [REPO], led)
        scan.spawn_stage_worker(CFG_R, work[0], led)
        for call in self.gh_calls:
            for verb in ("edit", "close", "create"):
                self.assertNotIn(verb, call, f"mutating gh call: {call}")
        # the lock label is added by main()'s transition path, never by this scan branch
        self.assertNotIn("factory:working-coding",
                         " ".join(" ".join(c) for c in self.gh_calls))


if __name__ == "__main__":
    unittest.main()
