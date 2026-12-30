#!/usr/bin/env python3
"""Rerun and revision gate tests for scripts/factory-scan.py (issues #31 and #36).

Covers spec §2.1-§2.4: one stage_from_action() that resolves rerun-<stage>, the scan's own
spawn path for a rerun, consumption of a rerun signal once the attempt it drove delivered
(fail-closed when the read is unusable), and the merge-gate precedence that keeps
approve-merge->merge reachable while reporting the conflict to the gate owner.

No network and no detached children: run(), subprocess.Popen and the gate helpers are
stubbed. Stub machinery is reused from tests/test_worker_lifecycle.py (CFG/REPO/KEY,
_StubSubprocess, issue_item), the same way tests/test_phase_precedence.py does.
"""
import importlib.util
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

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
# #45 review-2 F16: the comment IS the spec artifact, so a delivered report pastes it.
SPEC_PAYLOAD = ("## Scope\nDaily cleanup stays in dry mode, every stage logs once with measured "
                "seconds, the job log and specs stay local-only.\n## Acceptance criteria\nEach report binds the "
                "pasted specification to its own comment id and attempt.")


class RerunGateTest(unittest.TestCase):
    def setUp(self):
        from tests.test_worker_lifecycle import offline_skills
        self.tmp = tempfile.mkdtemp(prefix="factory-rerun-")
        offline_skills(self, scan, self.tmp)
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
        # F16/F20: the report pastes the artifact and is authored by the pipeline account.
        report = {"user": {"login": "Aethen22"},
                  "body": f"Spec #1 delivered\n{SPEC_PAYLOAD}\n<!-- factory-bot -->"}
        self.stub_gh(comments=[dict(report, created_at="2026-12-24T11:00:00Z")])
        self.assertFalse(scan.rerun_consumed(CFG_R, REPO, 1, "spec", [], led, "C1"))
        self.stub_gh(comments=[dict(report, created_at="2026-12-24T13:00:00Z")])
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

    def test_spec_rerun_stays_consumed_when_a_later_stage_moves_the_clock(self):
        """#45 review-2 F23: consumption binds to the delivered artifact, not to a timestamp a
        downstream stage overwrites. Without the proof the same owner command re-spends."""
        led = {"rerun_signal_id": "C1", "rerun_attempt": 2, "spec_attempt": 2,
               "spec_comment": f"{REPO}#1#issuecomment-77",
               "run_started_at": "2026-12-24T12:00:00+00:00"}
        scan._capture_rerun_proof(led, "spec", REPO, 1, [])
        self.assertEqual(led["rerun_proof"], {"kind": "comment", "attempt": 2, "comment_id": "77",
                                             "signal_id": "C1", "stage": "spec"})
        self.stub_gh(comments=[{"user": {"login": "Aethen22"}, "created_at": "2026-12-24T11:00:00Z",
                                 "body": f"Spec #1 delivered\n{SPEC_PAYLOAD}\n<!-- factory-bot -->"}])
        # A coding run moves the clock past the spec report: the clock path alone would say False.
        led.update(stage="coding", coding_attempt=1, run_started_at="2026-12-26T09:00:00+00:00")
        self.assertTrue(scan.rerun_delivered(CFG_R, REPO, 1, "spec", [], led))
        self.assertTrue(scan.rerun_consumed(CFG_R, REPO, 1, "spec", [], led, "C1"))
        # A proof for another attempt is not consumption.
        led["rerun_attempt"] = 3
        self.assertFalse(scan.rerun_delivered(CFG_R, REPO, 1, "spec", [], led))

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


class RevisionGateTest(unittest.TestCase):
    """Replay the interval on #35 between request, delivery and approval. No live state."""
    KEY = f"{REPO}#35"
    ISSUES = f"repos/{REPO}/issues"
    COMMENTS = f"{ISSUES}/35/comments"
    EVENTS = f"{ISSUES}/35/events"
    COMMITS = f"repos/{REPO}/commits?sha=factory-software-factory-35&path=docs/specs/issue-35.md"
    OLD = "2026-12-25T21:54:11Z"
    START = "2026-12-25T22:50:00Z"
    FRESH = "2026-12-25T23:01:40Z"
    NOTES = "Keep A: B\nSecond line: Still Mixed Case"
    WAIT = {"spec": "factory:spec-approval", "triage": "factory:awaiting-approval"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="factory-revise-")
        from tests.test_worker_lifecycle import offline_skills
        offline_skills(self, scan, tmp.name)
        self.addCleanup(tmp.cleanup)
        self.cfg = {**CFG_R, "approve_labels": {s: f"factory:approve-{s}" for s in self.WAIT},
                    "approve_comments": {"abort": "factory: abort", "merge": "factory: approve merge"}}
        self.calls, self.children, self.unavailable = [], [], set()
        self.labels = [self.WAIT["spec"]]
        self.command = {"id": 8078245256, "user": {"login": "Aethen22"},
                        "created_at": "2026-12-25T22:45:03Z", "body": f"factory: revise-spec: {self.NOTES}"}
        self.pages = {self.COMMENTS: [self.command], self.EVENTS: [], self.COMMITS: [],
                      self.ISSUES + "?state=closed": []}
        self.entry = {"spec_attempt": 1, "triage_attempt": 1}
        self.led = {self.KEY: self.entry}
        stubs = patch.multiple(
            scan, STATE=tmp.name, RUNS=os.path.join(tmp.name, "runs"),
            LEDGER=os.path.join(tmp.name, "ledger.json"), _LIVENESS_CHANGED=[],
            resolve_locations=lambda: (self.cfg, {}), repo_list=lambda cfg: ([REPO], []),
            scan_projects=lambda cfg, led: ([], []), log_progress=lambda ev: None,
            utc_now=lambda: "2026-12-25T23:10:00Z", run=self.gh,
            ensure_worker_worktree=lambda *a: (True, "stub"),
            probe_pid=lambda pid: (scan.PROBE_DEAD, "finished"),
            subprocess=_StubSubprocess(subprocess, self.children))
        stubs.start()
        self.addCleanup(stubs.stop)
        self.addCleanup(self.close_outputs)

    def close_outputs(self):
        for _, kwargs in self.children:
            kwargs["stdout"].close()

    def gh(self, args, timeout=60):
        self.assertEqual(args[:3], ["gh", "api", "--paginate"], args)  # no writes
        endpoint = args[3]
        self.calls.append(endpoint)
        if endpoint == self.ISSUES:
            return True, [issue_item(35, self.labels)]
        if endpoint in self.unavailable:
            return False, "unavailable"
        self.assertIn(endpoint, self.pages)  # exact issue, branch and path filters
        return True, self.pages[endpoint]

    def report(self, text, when=FRESH, payload=None):
        """F16/F20: a spec report must carry the pasted artifact and a pipeline author. A
        caller proving rejection passes payload='' for a pointer or status-only body."""
        if payload is None:
            body = f"{text}\n{SPEC_PAYLOAD}" if re.match(r"(?i)\s*#*\s*.*\bspec\b", text) else text
        else:
            body = f"{text}\n{payload}"
        return {"id": 8078539687, "user": {"login": "Aethen22"},
                "body": f"{body}\n{scan.BOT_MARKER}  \n", "created_at": when}

    def tick(self):
        output = io.StringIO()
        with redirect_stdout(output):
            scan.main()
        with open(os.path.join(scan.STATE, "pending.json"), encoding="utf-8") as fh:
            pending = json.load(fh)
        self.assertEqual(pending["spawned"], [])
        self.assertEqual(self.children, [])
        return output.getvalue().encode(), pending["work"]

    def test_pending_revision_revalidates_then_launches_once(self):
        scan.save_ledger(self.led)
        _, work = self.tick()
        self.assertEqual(work[0]["handoff"], 2)

        def gh(args, timeout=60):
            if args == ["gh", "api", self.ISSUES + "/35"]:
                return True, {**issue_item(35, self.labels), "state": "open"}
            return self.gh(args, timeout)

        def launch():
            return scan.launch_pending(self.cfg, self.KEY, "revise-spec")

        with patch.object(scan, "run", gh), patch.object(scan, "add_label", return_value=(True, "")) as lock:
            body = self.command["body"]
            self.command["body"] += " changed"
            self.assertFalse(launch()[0])
            lock.assert_not_called()
            self.command["body"] = body
            ok, msg = launch()
            self.assertTrue(ok, msg)
            self.assertFalse(launch()[0])
            lock.assert_called_once_with(REPO, 35, "factory:working-spec")
        self.assertEqual(len(self.children), 1)
        argv = self.children[0][0][0]
        self.assertEqual(argv[5:9], ["-s", "software-factory", "-s", "factory-spec"])
        with open(argv[3], encoding="utf-8") as fh:
            self.assertEqual(fh.read().count(self.NOTES), 1)
        self.assertEqual(scan.load_ledger()[self.KEY]["spec_attempt"], 2)

    def check_action(self, expected):
        lines, work = scan.scan_issues(self.cfg, [REPO], self.led)
        phase = scan.phase_from_labels(self.labels)
        expected_lines = [f"{self.KEY} {phase} {expected}"]
        if expected in ("revise-triage", "revise-spec"):
            expected_lines.append(f"{self.KEY} handoff {expected} ready")
        self.assertEqual(lines, expected_lines)
        self.assertEqual([w["action"] for w in work], [] if expected == "none" else [expected])
        return work[0] if work else None

    def launch(self, stage="spec"):
        self.check_action(f"revise-{stage}")
        self.entry.update(stage=stage, run_started_at=self.START, **{f"{stage}_attempt": 2})

    def prompt(self, item):
        ok, msg = scan.spawn_stage_worker(self.cfg, item, self.led)
        self.assertTrue(ok, msg)
        cmd = self.children[-1][0][0]
        with open(cmd[cmd.index("--query-file") + 1], encoding="utf-8") as fh:
            return fh.read()

    def local_spec(self):
        self.entry.update(spec_local=True, worktree=scan.worker_worktree(self.KEY))
        draft = Path(self.entry["worktree"], "docs/specs/issue-35.md")
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(SPEC_PAYLOAD, encoding="utf-8")

    def test_approval_and_binding_share_a_single_snapshot_and_configured_author(self):
        self.cfg["gate_owner"] = "FactoryOwner"
        self.entry.update(stage="spec", run_started_at=self.START)
        self.local_spec()
        self.labels.append(scan.APPROVE_SPEC)
        self.pages[self.EVENTS] = [{"event": "labeled", "label": {"name": scan.APPROVE_SPEC},
                                    "actor": {"login": "factoryowner"}, "created_at": "2026-12-25T23:05:00Z"}]
        report = self.report("Spec #35 delivered")
        self.pages[self.COMMENTS] = [report]
        self.check_action("none")
        self.assertNotIn("spec_comment", self.entry)
        approved = dict(report, id=77, user={"login": "FactoryOWNER"})
        later = dict(approved, id=78, created_at="2026-12-25T23:06:00Z")
        self.pages[self.COMMENTS] = [approved]
        tree = self.entry.pop("worktree")
        self.check_action("none")
        self.assertNotIn("spec_comment", self.entry)
        self.entry["worktree"] = tree
        self.calls.clear()

        def changing(args, timeout=60):
            if args[3] == self.COMMENTS and self.COMMENTS in self.calls:
                return True, [approved, later]
            return self.gh(args, timeout)

        with patch.object(scan, "run", changing):
            self.check_action("approve-spec->coding")
        self.assertEqual(self.calls.count(self.COMMENTS), 1)
        self.assertEqual(self.entry["spec_comment"], self.KEY + "#issuecomment-77")
        self.pages[self.COMMENTS] = [approved, later]
        self.check_action("none")
        self.pages[self.COMMENTS] = [dict(approved, updated_at=later["created_at"])]
        self.check_action("none")

    def test_revision_and_pending_revalidation_use_configured_owner(self):
        self.cfg["gate_owner"] = "FactoryOwner"
        self.command["user"] = {"login": "factoryowner"}
        self.launch()
        self.local_spec()
        report = self.report("Spec #35 revised")
        self.pages[self.COMMENTS].append(report)
        pending = self.check_action("revise-spec")  # default account is not proof
        pending["handoff"] = 3
        report["user"] = {"login": "FACTORYOWNER"}

        def gh(args, timeout=60):
            if args == ["gh", "api", self.ISSUES + "/35"]:
                return True, {**issue_item(35, self.labels), "state": "open"}
            return self.gh(args, timeout)

        with patch.object(scan, "run", gh):
            self.assertFalse(scan._handoff_current(self.cfg, pending, self.led))
        self.check_action("none")
        self.assertTrue(self.entry["revise_consumed"])

    def test_released_rerun_persists_on_idle_tick_and_survives_coding_spawn(self):
        self.command["body"] = "factory: rerun spec"
        self.pages[self.COMMENTS].append(dict(self.report("Spec #35 revised"), id=77))
        self.local_spec()
        self.entry.update(stage="spec", spec_attempt=2, lock=None,
                          run_started_at=self.START, rerun_signal_id=self.command["id"],
                          rerun_stage="spec", rerun_attempt=2, spec_comment=self.KEY + "#issuecomment-77")
        scan.save_ledger(self.led)
        self.assertEqual(self.tick()[1], [])
        saved = scan.load_ledger()[self.KEY]
        self.assertEqual(saved["rerun_proof"], {"signal_id": self.command["id"], "stage": "spec",
                                               "attempt": 2, "kind": "comment", "comment_id": "77"})
        self.labels.append(scan.APPROVE_SPEC)
        self.pages[self.EVENTS] = [{"event": "labeled", "label": {"name": scan.APPROVE_SPEC},
                                    "actor": {"login": "Aethen22"}, "created_at": "2026-12-25T23:05:00Z"}]
        with patch.object(scan, "add_label", return_value=(True, "")), \
             patch.object(scan, "prune_consumed", return_value=(True, "")):
            scan.main()
        saved = scan.load_ledger()[self.KEY]
        self.assertEqual(saved["stage"], "coding")
        self.assertNotEqual(saved["run_started_at"], self.START)
        self.labels = ["factory:coding"]
        scan.main()
        self.assertEqual(len(self.children), 1)
        self.assertEqual(scan.load_ledger()[self.KEY]["spec_attempt"], 2)

    def test_command_grammar_and_newest_valid_owner_signal(self):
        def parse(prefix="factory: revise"):
            return scan.gate_comment(REPO, 35, "aethen22", {}, prefix)

        for stage in self.WAIT:
            for sep in (" ", "-"):
                self.command["body"] = f"\n \n FaCtOrY: ReViSe{sep}{stage.upper()}: {self.NOTES}  \n"
                self.assertEqual(parse(), (f"revise:{stage}:{self.NOTES}", self.command["id"]))
        self.command["body"] = "\nFix.This-spec:\nA: B"
        self.assertEqual(parse("fix.this"), ("revise:spec:A: B", self.command["id"]))
        valid = "factory: revise spec: directive"
        for body in ("factory: revise coding: no", "factory: revise-build: no", "factory: revisespec: no",
                     "factory: revised: no", "factory: revise-spec:   \n", "factory: revise:",
                     "> " + valid, "Thoughts:\n" + valid, valid + scan.BOT_MARKER, valid + scan.PING_MARKER):
            self.command["body"] = body
            self.assertIsNone(parse(), body)
        self.pages[self.COMMENTS] = [{**self.command, "body": valid},
                                    {**self.command, "id": 2, "body": "factory: revise: Clarify"},
                                    {**self.command, "id": 3, "body": valid, "user": {"login": "other"}}]
        self.assertEqual(parse(), ("revise::Clarify", 2))

    def test_only_matching_wait_and_shorthand_does_not_change_gates(self):
        self.labels = [self.WAIT["triage"]]
        self.check_action("none")  # explicit spec request
        self.assertNotIn("revise_signal_id", self.entry)
        self.command["body"] = "factory: revise: Clarify"
        self.assertEqual(self.check_action("revise-triage")["stage"], "triage")
        self.labels = [self.WAIT["spec"]]
        self.check_action("none")
        self.assertEqual(self.entry["revise_stage"], "triage")
        self.labels = BUILD
        self.check_action("none")
        self.pages[self.COMMENTS].append({**self.command, "id": 3, "body": "factory: approve merge"})
        self.check_action("approve-merge->merge")
        self.labels = [self.WAIT["triage"]]
        self.pages[self.COMMENTS].append({**self.command, "id": 4, "body": "factory: abort"})
        self.check_action("abort")

    def test_pending_and_consumed_are_durable_and_digest_is_stable(self):
        for stage, title in (("spec", "The revised spec lets the factory install its own routines."),
                             ("triage", "### Triage result: bugfix")):
            with self.subTest(stage=stage):
                self.labels = [self.WAIT[stage]]
                self.command["body"] = f"factory: revise-{stage}: {self.NOTES}"
                self.pages[self.COMMENTS] = [self.command]
                scan.save_ledger(self.led)
                _, work = self.tick()
                self.assertEqual(work[0]["action"], f"revise-{stage}")
                self.assertEqual(work[0]["stage"], stage)
                self.assertEqual(work[0]["signal"], [f"revise:{stage}:{self.NOTES}", 8078245256])
                saved = scan.load_ledger()
                record = saved[self.KEY]
                self.assertEqual(record["revise_signal_id"], self.command["id"])
                self.assertEqual(record["revise_stage"], stage)
                self.assertEqual(record["revise_attempt"], 2)
                self.assertEqual(record[f"{stage}_attempt"], 1)
                self.assertNotIn("run_started_at", record)
                self.assertEqual(record["scope"], self.NOTES)
                record.update(stage=stage, run_started_at=self.START, **{f"{stage}_attempt": 2})
                scan.save_ledger(saved)
                self.pages[self.COMMENTS] = json.dumps([self.command]) + "\n" + json.dumps([self.report(title)])
                self.calls.clear()
                delivered = self.tick()
                self.assertEqual(delivered, (f"REPOS 1\n{self.KEY} await-{stage}-approval none\n".encode(), []))
                self.assertEqual(self.calls.count(self.COMMENTS), 1)
                self.assertNotIn(self.COMMITS, self.calls)
                self.assertNotIn(self.EVENTS, self.calls)
                record = scan.load_ledger()[self.KEY]
                self.assertTrue(record["revise_consumed"])
                self.assertEqual(record["scope"], "")
                self.assertNotIn("revise_notes", record)
                self.assertEqual(self.tick(), delivered)
                self.pages[self.COMMENTS] = [self.command]  # lost proof cannot reopen a spent request
                self.unavailable.update([self.EVENTS, self.COMMITS])
                with patch.object(scan, "save_ledger") as save:
                    self.assertEqual(self.tick(), delivered)
                    save.assert_not_called()

    def test_shorthand_first_seen_with_approval_cannot_follow_it_to_spec(self):
        self.command["body"] = "factory: revise: Clarify"
        self.labels = [self.WAIT["triage"], scan.APPROVE_TRIAGE]
        self.pages[self.EVENTS] = [{"event": "labeled", "label": {"name": scan.APPROVE_TRIAGE},
                                    "actor": {"login": "Aethen22"}, "created_at": self.FRESH}]
        item = self.check_action("approve-triage->spec")
        self.assertNotIn("Clarify", self.prompt(item))
        self.labels = [self.WAIT["spec"]]
        self.check_action("none")

    def test_triage_requires_a_fresh_label_event_and_current_label(self):
        label = self.WAIT["triage"]
        self.labels = [label]
        self.command["body"] = "factory: revise triage: Add tests"
        self.launch("triage")
        event = {"event": "labeled", "label": {"name": label}, "created_at": self.START}
        for events in ([], [{**event, "created_at": self.OLD}], [{**event, "event": "unlabeled"}],
                       [{**event, "label": {"name": "bugfix"}}], [{**event, "created_at": "bad"}]):
            self.pages[self.EVENTS] = events
            self.check_action("revise-triage")
        self.pages[self.EVENTS] = "[]\n" + json.dumps([event])
        self.assertIs(scan.revise_delivered(REPO, 35, "triage", [], self.entry, []), False)
        self.check_action("none")
        self.assertTrue(self.entry["revise_consumed"])

    def test_scoped_triage_reuses_the_proposal_and_does_not_repeat_a_delivered_revision(self):
        self.labels = [self.WAIT["triage"]]
        self.command["body"] = "factory: revise triage: Also cover Go and Terraform"
        data = {"type": "enhancement", "complexity": "high", "repo_action": "modify_existing",
                "target_repo": REPO, "scope": "Quality gates", "files_touched": ["scan.py"],
                "test_plan": ["Check coverage"], "risks": ["New dependencies"]}
        block = "```json\n" + json.dumps(data) + "\n```"
        original = self.report("## Triage proposal — #35 Code quality and security gates",
                               self.OLD, block)
        original["id"] = 70
        comments = self.pages[self.COMMENTS] = [
            original, dict(original, id=71, user={"login": "foreign"}),
            dict(original, id=72, updated_at=self.FRESH),
            dict(original, id=73, body=original["body"].replace(scan.BOT_MARKER, "")),
            dict(original, id=74, body=original["body"].replace("#35", "#36")),
            dict(original, id=75, body=original["body"].replace('"risks"', '"other"')),
            self.command]
        item = self.check_action("revise-triage")
        self.calls.clear()
        prompt = self.prompt(item)
        self.assertIn(self.KEY + "#issuecomment-70", prompt)
        self.assertEqual(prompt.count("Also cover Go and Terraform"), 1)
        self.assertEqual(self.calls.count(self.COMMENTS), 1)
        self.entry["run_started_at"] = self.START
        revised = self.report("## Triage proposal (revision 2) — #35 Code quality and security gates",
                              self.FRESH, block)
        comments.append(dict(revised, id=80, user={"login": "other"}))
        comments.append(dict(revised, id=81, updated_at="2026-12-25T23:05:00Z"))
        comments.append(dict(revised, id=82, body=revised["body"].replace(block, "```json\n{}\n```")))
        comments.append(dict(revised, id=83, body=revised["body"].replace(block, "```json\n{\n```")))
        comments.append(dict(revised, id=84, body=revised["body"].replace('["New dependencies"]', 'null')))
        self.check_action("revise-triage")
        comments.append(revised)
        self.check_action("none")
        self.assertTrue(self.entry["revise_consumed"])

        comments.append(dict(self.command, id=99, body="factory: rerun triage: Check the Go version"))
        prompt = self.prompt(self.check_action("rerun-triage"))
        self.assertIn(self.KEY + "#issuecomment-8078539687", prompt)
        self.assertEqual(prompt.count("Check the Go version"), 1)
        self.assertNotIn("Also cover Go and Terraform", prompt)
        comments.append(dict(self.command, id=100, body="factory: rerun triage"))
        self.assertNotIn("triage_comment", self.prompt(self.check_action("rerun-triage")))

    def test_commit_only_proves_the_filtered_branch_and_file(self):
        self.launch()
        commit = {"sha": "9bff81cbef727d8a62fee5815d590537c081d225",
                  "commit": {"committer": {"date": "2026-12-25T23:01:13Z"}}}
        self.pages[self.COMMITS] = [{**commit, "commit": {"committer": {"date": self.OLD}}}]
        self.pages[self.COMMITS.replace("issue-35", "issue-36")] = [commit]
        self.check_action("revise-spec")
        self.assertIn(self.COMMITS, self.calls)
        self.entry["branch"] = "topic/scope&test"
        branch_url = self.COMMITS.replace("factory-software-factory-35", "topic/scope%26test")
        self.pages[self.COMMITS] = [commit]  # fresh on the default issue branch, not ours
        self.pages[branch_url] = []
        self.check_action("revise-spec")
        self.pages[branch_url] = [commit]
        self.check_action("none")
        self.assertTrue(self.entry["revise_consumed"])

    def test_failed_or_malformed_reads_keep_the_same_target_until_proven(self):
        self.launch()
        self.unavailable.add(self.COMMENTS)
        before = self.entry.copy()
        self.check_action("none")
        self.assertEqual(self.entry, before)
        self.unavailable = {self.COMMITS}
        self.check_action("revise-spec")
        self.unavailable.clear()
        for bad in (None, "not json", {}, "[]\n{}", [None], [{"sha": ""}],
                    [{"commit": {"committer": {"date": self.FRESH}}}],
                    [{"sha": "not a sha", "commit": {"committer": {"date": self.FRESH}}}],
                    [{"sha": "a" * 40, "commit": {"committer": {"date": "bad"}}}]):
            self.pages[self.COMMITS] = bad
            self.assertIsNone(scan.revise_delivered(REPO, 35, "spec", self.labels, self.entry, []))
            self.check_action("revise-spec")
            self.assertEqual(self.entry, before)
        self.pages[self.COMMENTS].append(self.report("[Read the spec](docs/specs/issue-35.md)"))
        self.check_action("none")
        self.assertEqual(self.entry["revise_attempt"], 2)
        self.assertEqual(self.entry["spec_attempt"], 2)

    def test_unrelated_or_stale_reports_cannot_consume(self):
        self.launch()
        self.pages[self.COMMENTS] += [
            {**self.report("Spec delivered", self.OLD), "updated_at": self.FRESH},
            self.report("Triage result"), self.report("Coding complete. See docs/specs/issue-35.md"),
            self.report("Spec approval requested"), self.report("Spec worker started"),
            self.report("Spec delivered: docs/specs/issue-36.md"), self.report("Spec ping"),
            self.report(f"Spec report\n{scan.PING_MARKER}"), self.report("> Spec delivered"),
            {"body": "Spec delivered", "created_at": self.FRESH},
            {"body": f"Spec delivered\n> {scan.BOT_MARKER}", "created_at": self.FRESH},
            {"body": f"Spec delivered\n{scan.BOT_MARKER}\nquoted", "created_at": self.FRESH}]
        self.check_action("revise-spec")
        self.assertIs(scan.revise_delivered(REPO, 35, "spec", self.labels, self.entry,
                                            self.pages[self.COMMENTS]), False)
        self.pages[self.COMMENTS].append(self.report("Spec delivered", "bad"))
        self.check_action("revise-spec")
        self.pages[self.COMMENTS].append(self.report("Spec delivered", self.START))
        self.check_action("none")

    def test_refused_unstarted_and_wrong_clock_cannot_borrow_proof(self):
        self.entry.update(stage="spec", run_started_at=self.OLD)
        self.pages[self.COMMENTS].append(self.report("Spec ready for review"))
        item = self.check_action("revise-spec")
        with patch.object(scan, "reverify_before_spawn", return_value=(False, "busy")):
            self.assertFalse(scan.spawn_stage_worker(self.cfg, item, self.led)[0])
        self.check_action("revise-spec")
        self.assertEqual(self.entry["spec_attempt"], 1)
        self.entry["spec_attempt"] = 2
        for stage, stamp in (("coding", self.START), (None, self.START), ("spec", self.OLD),
                             ("spec", "2026-12-25T22:00:00Z"),
                             ("spec", None), ("spec", "oops"), ("spec", "2099-01-01T00:00:00Z")):
            self.entry.update(stage=stage, run_started_at=stamp)
            self.check_action("revise-spec")
            self.assertEqual(self.entry["revise_attempt"], 2)
        self.entry.update(stage="spec", run_started_at=self.START, spec_attempt=3)
        self.check_action("none")  # retry of the same request
        self.pages[self.COMMENTS].append({**self.command, "id": 99})
        self.check_action("revise-spec")
        self.assertEqual(self.entry["revise_signal_id"], 99)
        self.assertEqual(self.entry["revise_attempt"], 4)
        self.assertFalse(self.entry["revise_consumed"])
        self.assertEqual(self.children, [])

    def test_live_lock_wins_but_dead_worker_can_retry(self):
        self.labels.append("factory:working-spec")
        self.entry.update(stage="spec", spec_attempt=55,
                          run_started_at=scan.datetime.now(scan.timezone.utc).isoformat(), pid=42)
        with patch.object(scan, "probe_pid", return_value=(scan.PROBE_ALIVE, "running")):
            self.check_action("none")
        self.check_action("orphan-spec->respawn")
        self.assertNotIn("revise_signal_id", self.entry)
        self.labels.remove("factory:working-spec")
        item = self.check_action("revise-spec")
        ok, msg = scan.spawn_stage_worker(self.cfg, item, self.led)
        self.assertTrue(ok, msg)
        self.assertEqual(self.entry["spec_attempt"], 56)
        self.assertFalse(self.entry["revise_consumed"])
        self.assertEqual(len(self.children), 1)

    def test_prompt_once_for_attempt_and_retry_never_for_approval(self):
        prose = "Use the documented spelling."
        self.pages[self.COMMENTS].insert(0, {**self.command, "id": 1, "body": prose})
        item = self.check_action("revise-spec")
        prompt = self.prompt(item)
        self.assertEqual(prompt.count(self.NOTES), 1)
        self.assertNotIn("revise-spec:", prompt)
        self.assertIn(prose, prompt)
        self.labels.append("factory:working-spec")
        retry = self.check_action("orphan-spec->respawn")
        self.assertEqual(self.prompt(retry).count(self.NOTES), 1)
        self.labels = [self.WAIT["spec"], scan.APPROVE_SPEC]
        self.entry.update(run_started_at=self.START, lock=None)
        self.pages[self.COMMENTS].append(self.report("Spec #35 revised\nFull spec and acceptance criteria"))
        draft = Path(self.entry["worktree"], "docs/specs/issue-35.md")
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text("Full spec and acceptance criteria\n" + SPEC_PAYLOAD, encoding="utf-8")
        approved = {"actor": "Aethen22", "ts": "2026-12-25T23:05:00Z"}
        self.pages[self.EVENTS] = [{"event": "labeled", "label": {"name": scan.APPROVE_SPEC},
                                    "actor": {"login": approved["actor"]}, "created_at": approved["ts"]}]
        transition = self.check_action("approve-spec->coding")
        self.assertEqual(transition["stage"], "coding")
        self.assertEqual(transition["approval_meta"], {"spec": approved})
        self.assertEqual(transition["prune"], scan.PRUNE_ON_APPROVE_SPEC)
        self.assertIsNone(transition["signal"])
        self.assertTrue(self.entry["revise_consumed"])
        self.assertEqual(self.entry["scope"], "")
        prompt = self.prompt({**transition, "signal": item["signal"]})
        self.assertIn("#issuecomment-8078539687", prompt)
        self.assertIn(prose, prompt)
        self.assertNotIn(self.NOTES, prompt)
        self.assertNotIn("revise-spec:", prompt)
        self.assertNotIn("Scope this attempt", prompt)

    def test_unrelated_scope_and_rerun_identity_are_not_revision_state(self):
        for scope in (self.NOTES, "separate task"):
            prior = {"scope": scope, "rerun_attempt": 3, "rerun_signal_id": 9}
            self.entry.clear()
            self.entry.update(spec_attempt=1, **prior)
            self.launch()
            self.assertEqual(self.entry["scope"], scope)
            self.pages[self.COMMENTS] = [self.command, self.report("Spec #35 delivered\nThe full spec text")]
            self.check_action("none")
            self.assertTrue(self.entry["revise_consumed"])
            self.assertEqual({k: self.entry[k] for k in prior}, prior)
            prompt = self.prompt({"key": self.KEY, "repo": REPO, "number": 35,
                                  "action": "approve-spec->coding"})
            self.assertNotIn(self.NOTES, prompt)
            self.assertNotIn("Scope this attempt", prompt)

    # --- #38 review F1: negation or in-progress wording is never delivery proof ----------
    def test_negated_or_in_progress_titles_cannot_consume(self):
        for title in ("Spec revision started; no changes yet.", "Spec: not delivered",
                     "Spec: work in progress", "Spec report: nothing changed",
                     "Spec awaiting owner input", "Spec revision planned", "Spec: incomplete"):
            with self.subTest(title=title):
                self.assertFalse(scan._revision_report(self.report(title)["body"], "spec", 35), title)
        for stage, title in (("spec", "Spec delivered"), ("spec", "### Spec ready for review"),
                             ("spec", "Spec complete."), ("spec", "The revised spec is on the branch."),
                             ("triage", "### Triage result: bugfix")):
            with self.subTest(title=title):
                self.assertTrue(scan._revision_report(self.report(title)["body"], stage, 35), title)

        self.launch()
        self.pages[self.COMMENTS] = [self.command, self.report("Spec revision started; no changes yet.")]
        self.assertIs(scan.revise_delivered(REPO, 35, "spec", self.labels, self.entry,
                                            self.pages[self.COMMENTS]), False)
        self.check_action("revise-spec")          # nothing revised: the request stays live
        self.assertFalse(self.entry["revise_consumed"])
        self.pages[self.COMMENTS].append(self.report("Spec #35 revised\nSpec and test plan"))
        self.check_action("none")                 # genuine delivery consumes it
        self.assertTrue(self.entry["revise_consumed"])

    # --- #38 review F2: a spent rerun command is not guidance for the next worker --------
    def test_spent_rerun_command_never_reaches_a_worker_prompt(self):
        prose = {**self.command, "id": 1, "created_at": self.OLD, "body": "Use the documented spelling."}
        rerun = {**self.command, "id": 2, "created_at": self.OLD,
                 "body": "factory: rerun spec: finish part B\nsecond scope line"}
        self.assertEqual(scan._rerun_command("factory: rerun spec: part B", CFG_R["rerun_prefix"]),
                         ("spec", "part B"))
        self.assertIsNone(scan._rerun_command("factory: rerun merge: x", CFG_R["rerun_prefix"]))
        self.assertIsNone(scan._rerun_command("ordinary prose", CFG_R["rerun_prefix"]))
        self.pages[self.COMMENTS] = [prose, rerun, self.command]
        self.assertEqual(scan.latest_owner_comment(REPO, 35, "aethen22",
                                                  rerun_prefix=CFG_R["rerun_prefix"]), prose["body"])
        self.assertEqual(scan.latest_owner_comment(REPO, 35, "aethen22"), rerun["body"])

        item = self.check_action("revise-spec")
        prompt = self.prompt(item)
        self.assertIn(self.NOTES, prompt)
        self.assertIn(prose["body"], prompt)
        self.assertNotIn("factory: rerun", prompt)
        self.assertNotIn("finish part B", prompt)
        self.assertNotIn("second scope line", prompt)

        self.launch()                             # the run the delivery report must follow
        self.entry.update(spec_local=True, spec_comment="stale")
        self.pages[self.COMMENTS].append(self.report("Spec #35 revised\nScope, plan and tests"))
        draft = Path(self.entry["worktree"], "docs/specs/issue-35.md")
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text("Scope, plan and tests\n" + SPEC_PAYLOAD, encoding="utf-8")
        self.check_action("none")
        self.assertTrue(self.entry["revise_consumed"])
        self.assertEqual(self.entry["spec_comment"], f"{REPO}#35#issuecomment-8078539687")
        self.labels = [self.WAIT["spec"], scan.APPROVE_SPEC]
        self.entry.update(run_started_at=self.START)
        self.pages[self.EVENTS] = [{"event": "labeled", "label": {"name": scan.APPROVE_SPEC},
                                    "actor": {"login": "Aethen22"}, "created_at": "2026-12-25T23:05:00Z"}]
        prompt = self.prompt(self.check_action("approve-spec->coding"))
        self.assertIn(prose["body"], prompt)
        self.assertNotIn("factory: rerun", prompt)
        self.assertNotIn("finish part B", prompt)
        self.assertNotIn("Scope this attempt", prompt)

    def test_rerun_and_its_retry_do_not_inherit_pending_revision(self):
        self.launch()
        self.pages[self.COMMENTS].append({**self.command, "id": 88, "body": "factory: rerun spec: part B"})
        item = self.check_action("rerun-spec")
        self.assertNotIn("revise_owns_scope", self.entry)
        self.assertEqual(self.entry["scope"], "part B")
        prompt = self.prompt(item)
        self.assertIn("Scope this attempt to exactly: part B", prompt)
        self.assertNotIn(self.NOTES, prompt)
        self.labels.append("factory:working-spec")
        self.unavailable.add(self.COMMENTS)  # a retry must not need the owner's command again
        prompt = self.prompt(self.check_action("orphan-spec->respawn"))
        self.assertIn("Scope this attempt to exactly: part B", prompt)
        self.assertNotIn(self.NOTES, prompt)


if __name__ == "__main__":
    unittest.main()
