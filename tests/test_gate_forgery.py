#!/usr/bin/env python3
"""Gate-forgery tests for scripts/factory-scan.py (issue #7).

Actor alone is not evidence: every pipeline write uses the gate owner's token, so a stage
worker that labels factory:approve-* on itself reports actor == Aethen22. Verification moves
from "who labeled" to "was anything bot-written at or after the label", plus a post-run
assertion that strips a label forged inside the run window.

Reuses the stub machinery and git-repo fixture from tests/test_worker_lifecycle.py
(_StubSubprocess, issue_item, CFG/REPO/KEY, LifecycleTest.setUp). No network, no children.
"""
import os
import unittest
from datetime import datetime, timedelta, timezone

from tests.test_worker_lifecycle import CFG, KEY, REPO, LifecycleTest, issue_item, scan

CFG_A = {**CFG, "approve_labels": {"triage": "factory:approve-triage",
                                   "spec": "factory:approve-spec",
                                   "merge": "factory:approve-merge"},
         "abort_label": "factory:abort"}
TRIAGE = "factory:approve-triage"
SPEC = "factory:approve-spec"
NOW = datetime.now(timezone.utc)


def iso(dt):
    return dt.isoformat()


def labeled(label, login, at):
    return {"event": "labeled", "label": {"name": label},
            "actor": {"login": login}, "created_at": iso(at)}


def bot_comment(at, body="worker report"):
    return {"user": {"login": "Aethen22"}, "body": f"{body}\n<!-- factory-bot -->",
            "created_at": iso(at)}


class ForgeryTest(LifecycleTest):
    """LifecycleTest.stub_gh pins issue_events_actor_label to False; these tests un-pin it and
    add canned events, so the real ordering rule runs."""

    def stub_gh(self, issues=None, comments=None, events=None, prs=None):
        super().stub_gh(issues=issues, comments=comments, prs=prs)

        def fake_run(args, timeout=60):
            self.gh_calls.append(list(args))
            joined = " ".join(args)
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
        scan.issue_events_actor_label = self.orig["issue_events_actor_label"]
        return fake_run

    # --- spec S1: the approval verdict ---------------------------------------------------
    def test_self_applied_label_rejected_by_later_bot_comment(self):
        t = NOW - timedelta(minutes=5)
        self.stub_gh([issue_item(1, ["factory:awaiting-approval", TRIAGE])],
                     events=[labeled(TRIAGE, "Aethen22", t)],
                     comments=[bot_comment(t + timedelta(seconds=1))])
        self.assertIsNone(scan.issue_events_actor_label(REPO, 1, TRIAGE, "aethen22"))
        lines, work = scan.scan_issues(CFG_A, [REPO], {})
        self.assertEqual(lines, [f"{KEY} await-triage-approval none"])
        self.assertEqual(work, [])

    def test_owner_approval_after_the_last_bot_comment_accepted(self):
        t = NOW - timedelta(minutes=5)
        self.stub_gh([issue_item(1, ["factory:awaiting-approval", TRIAGE])],
                     events=[labeled(TRIAGE, "Aethen22", t)],
                     comments=[bot_comment(t - timedelta(minutes=13))])
        rec = scan.issue_events_actor_label(REPO, 1, TRIAGE, "aethen22")
        self.assertTrue(rec)
        self.assertEqual(rec["actor"], "Aethen22")
        self.assertEqual(rec["ts"], iso(t))
        lines, work = scan.scan_issues(CFG_A, [REPO], {})
        self.assertEqual(lines, [f"{KEY} await-triage-approval approve-triage->spec"])
        self.assertEqual(work[0]["approved"]["triage"], True)
        self.assertEqual(work[0]["approval_meta"]["triage"]["actor"], "Aethen22")

    def test_same_second_tie_rejected(self):
        t = NOW - timedelta(minutes=5)
        self.stub_gh([issue_item(1, ["factory:awaiting-approval", TRIAGE])],
                     events=[labeled(TRIAGE, "Aethen22", t)],
                     comments=[bot_comment(t)])        # created_at == label createdAt
        self.assertIsNone(scan.issue_events_actor_label(REPO, 1, TRIAGE, "aethen22"))

    def test_unparsable_timestamp_rejected(self):
        self.stub_gh([issue_item(1, ["factory:awaiting-approval", TRIAGE])],
                     events=[{"event": "labeled", "label": {"name": TRIAGE},
                              "actor": {"login": "Aethen22"}, "created_at": "not-a-date"}])
        self.assertIsNone(scan.issue_events_actor_label(REPO, 1, TRIAGE, "aethen22"))
        lines, work = scan.scan_issues(CFG_A, [REPO], {})
        self.assertEqual(lines, [f"{KEY} await-triage-approval none"])
        self.assertEqual(work, [])

    def test_non_owner_actor_rejected(self):
        t = NOW - timedelta(minutes=5)
        self.stub_gh([issue_item(1, ["factory:awaiting-approval", TRIAGE])],
                     events=[labeled(TRIAGE, "SomeoneElse", t)])
        self.assertIsNone(scan.issue_events_actor_label(REPO, 1, TRIAGE, "aethen22"))

    def test_newest_owner_label_wins(self):
        old, new = NOW - timedelta(hours=2), NOW - timedelta(minutes=1)
        self.stub_gh([issue_item(1, ["factory:awaiting-approval", TRIAGE])],
                     events=[labeled(TRIAGE, "Aethen22", old), labeled(TRIAGE, "Aethen22", new)],
                     comments=[bot_comment(old + timedelta(minutes=1))])
        rec = scan.issue_events_actor_label(REPO, 1, TRIAGE, "aethen22")
        self.assertTrue(rec)
        self.assertEqual(rec["ts"], iso(new))

    def test_return_contract_keeps_truthiness_at_the_call_site(self):
        labels = ["factory:awaiting-approval", TRIAGE]
        self.stub_gh([issue_item(1, labels)])
        for pinned in (True, {"actor": "Aethen22", "ts": iso(NOW)}, False, None):
            scan.issue_events_actor_label = lambda *a, _p=pinned: _p
            lines, work = scan.scan_issues(CFG_A, [REPO], {})
            if pinned:
                self.assertEqual(lines, [f"{KEY} await-triage-approval approve-triage->spec"])
                self.assertIs(work[0]["approved"]["triage"], True)
            else:
                self.assertEqual(lines, [f"{KEY} await-triage-approval none"])

    def test_parse_ts_accepts_z_and_offset(self):
        a = scan._parse_ts("2026-12-24T01:07:30Z")
        b = scan._parse_ts("2026-12-24T01:07:30+00:00")
        self.assertEqual(a, b)
        self.assertEqual(a.tzinfo, b.tzinfo)
        self.assertIsNone(scan._utc("nope"))
        self.assertIsNone(scan._utc(None))

    # --- spec S3: post-run assertion ----------------------------------------------------
    def test_forged_label_inside_run_window_is_stripped(self):
        started = NOW - timedelta(hours=1)
        out = self.footer_file("forge-spec.out")        # mtime ~ now -> window end
        led = {KEY: self.entry(stage="spec", lock="factory:working-spec",
                               phase="spec-in-flight", run_started_at=iso(started), run_out=out)}
        self.stub_gh([issue_item(1, ["factory:working-spec", SPEC])],
                     events=[labeled(SPEC, "Aethen22", started + timedelta(seconds=5))],
                     comments=[bot_comment(started + timedelta(minutes=30))])
        lines, work = scan.scan_issues(CFG_A, [REPO], led)
        self.assertEqual(lines, [f"{KEY} spec-in-flight forge-spec"])
        seq = [" ".join(c) for c in self.gh_calls]
        self.assertTrue(any("--remove-label" in s and SPEC in s for s in seq),
                        f"approval label not stripped: {seq}")
        self.assertTrue(any("--remove-label" in s and "factory:working-spec" in s for s in seq))
        self.assertTrue(any("--add-label" in s and scan.ESCALATED in s for s in seq))
        ping = [c for c in self.gh_calls if "comment" in c]
        self.assertEqual(len(ping), 1)
        self.assertIn("--body-file", ping[0])
        body = open(ping[0][-1], encoding="utf-8").read()
        self.assertTrue(body.endswith(scan.BOT_MARKER))
        self.assertIn(SPEC, body)
        esc = [l for l in self.logs if l.get("status") == "escalated"]
        self.assertEqual(len(esc), 1)
        self.assertEqual(esc[0]["stage"], "spec")
        self.assertIn(SPEC, esc[0]["error"])
        # phase must NOT advance, and the lock is released by the tick, not the worker.
        self.assertEqual(led[KEY]["phase"], "escalated")
        self.assertIsNone(led[KEY]["lock"])
        self.assertNotIn("collect-spec", [w["action"] for w in work])

    def test_owner_approval_mid_run_preserved(self):
        started = NOW - timedelta(hours=1)
        out = self.footer_file("mid-run.out")
        led = {KEY: self.entry(stage="spec", lock="factory:working-spec",
                               phase="spec-in-flight", run_started_at=iso(started), run_out=out)}
        self.stub_gh([issue_item(1, ["factory:working-spec", SPEC])],
                     events=[labeled(SPEC, "Aethen22", started + timedelta(minutes=30))],
                     comments=[bot_comment(started + timedelta(minutes=20))])
        self.assertEqual(scan.forged_labels_in_window(CFG_A, REPO, 1, iso(started),
                                                     scan.run_window_end(led[KEY])), [])
        lines, _ = scan.scan_issues(CFG_A, [REPO], led)
        self.assertEqual(lines, [f"{KEY} spec-in-flight collect-spec"])
        self.assertNotIn("--remove-label", " ".join(" ".join(c) for c in self.gh_calls))

    def test_forged_check_runs_before_the_deliverable_decision(self):
        # Order invariant (spec S6): a footer + a deliverable must still NOT advance the phase
        # when a label was forged inside the window.
        started = NOW - timedelta(hours=1)
        out = self.footer_file("forge-coding.out")
        led = {KEY: self.entry(run_started_at=iso(started), run_out=out, coding_attempt=1)}
        self.stub_gh([issue_item(1, ["factory:working-coding", TRIAGE])],
                     events=[labeled(TRIAGE, "Aethen22", started + timedelta(seconds=5))],
                     comments=[bot_comment(started + timedelta(minutes=30))],
                     prs=[{"headRefName": "factory-software-factory-1"}])
        lines, _ = scan.scan_issues(CFG_A, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding-in-flight forge-coding"])
        self.assertEqual(led[KEY]["phase"], "escalated")

    def test_label_outside_the_window_is_not_stripped(self):
        started = NOW - timedelta(hours=1)
        out = self.footer_file("old-label.out")
        led = {KEY: self.entry(stage="spec", lock="factory:working-spec",
                               phase="spec-in-flight", run_started_at=iso(started), run_out=out)}
        self.stub_gh([issue_item(1, ["factory:working-spec", SPEC])],
                     events=[labeled(SPEC, "Aethen22", started - timedelta(days=1))],
                     comments=[bot_comment(started + timedelta(minutes=30))])
        self.assertEqual(scan.forged_labels_in_window(CFG_A, REPO, 1, iso(started),
                                                     scan.run_window_end(led[KEY])), [])

    def test_missing_run_output_still_gets_a_window(self):
        started = NOW - timedelta(hours=1)
        end = scan.run_window_end({"run_out": os.path.join(scan.RUNS, "absent.out")})
        self.assertTrue(end >= iso(started))

    # --- prompt prohibition (spec S2) ---------------------------------------------------
    def test_spawn_prompt_bans_approval_labels(self):
        led = {KEY: self.entry()}
        ok, msg = scan.spawn_stage_worker(CFG_A, {"key": KEY, "repo": REPO, "number": 1,
                                                 "action": "orphan-coding->respawn",
                                                 "signal": None}, led)
        self.assertTrue(ok, msg)
        prompt = os.path.join(scan.STATE, "aethen22org-software-factory-1-coding-1.prompt")
        body = open(prompt, encoding="utf-8").read()
        self.assertIn("never add, remove or re-add any factory:approve-*", body)
        self.assertIn("factory:abort", body)
        self.assertIn("gate owner alone", body)

    # --- digest stability ---------------------------------------------------------------
    def test_digest_bytes_stable_with_forgery_fixtures(self):
        started = NOW - timedelta(hours=1)
        out = self.footer_file("stable.out")
        led = {KEY: self.entry(stage="spec", lock="factory:working-spec",
                               phase="spec-in-flight", run_started_at=iso(started), run_out=out)}
        self.stub_gh([issue_item(1, ["factory:working-spec", SPEC])],
                     events=[labeled(SPEC, "Aethen22", started + timedelta(seconds=5))],
                     comments=[bot_comment(started + timedelta(minutes=30))])
        a, _ = scan.scan_issues(CFG_A, [REPO], {})
        b, _ = scan.scan_issues(CFG_A, [REPO], {})
        self.assertEqual(sorted(a), sorted(b))
        joined = "\n".join(a)
        for bad in ("attempt", "pid", "worktree", "/runs/"):
            self.assertNotIn(bad, joined)


if __name__ == "__main__":
    unittest.main()
