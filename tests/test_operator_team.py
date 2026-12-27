"""Operator authority comes from live team membership, never from a worker receipt."""
import io
import json
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from tests.test_worker_lifecycle import CONFIG, KEY, REPO, scan


AT = "2026-12-24T11:00:00Z"
LATER = "2026-12-24T12:00:00Z"
TEAM = "orgs/aethen22org/teams/collaborators/memberships/"


def command(text, actor="Alice", at=AT):
    return {"id": 5, "user": {"login": actor}, "body": text, "created_at": at}


def label(name, actor="Bob", at=AT):
    return {"event": "labeled", "label": {"name": name}, "actor": {"login": actor}, "created_at": at}


class TeamTest(unittest.TestCase):
    def setUp(self):
        self.active = {"alice", "bob"}
        self.lookups, self.comments, self.events = [], [], []
        self.issue = {"number": 1, "user": {"login": "outside"}, "created_at": AT, "state": "open"}
        self.enterContext(patch.object(scan, "run", self.gh))
        self.add = self.enterContext(patch.object(scan, "add_label", return_value=(True, "")))
        self.enterContext(patch.object(scan, "log_progress"))

    def gh(self, args, timeout=60):
        self.assertEqual(args[:2], ["gh", "api"])
        endpoint = args[3] if args[2] == "--paginate" else args[2]
        if endpoint.startswith(TEAM):
            user = endpoint[len(TEAM):]
            self.lookups.append(user)
            return True, {"state": "active" if user in self.active else "pending"}
        if endpoint.endswith("/events"):
            return True, self.events
        if endpoint.endswith("/comments"):
            return True, self.comments
        if endpoint.endswith("/issues"):
            return True, [self.issue]
        if endpoint.endswith("/issues/1"):
            return True, self.issue
        self.fail(f"unexpected GitHub request {args}")

    def work(self, *labels, ledger=None):
        self.issue["labels"] = [{"name": name} for name in labels]
        return scan.scan_issues(CONFIG, [REPO], ledger if ledger is not None else {})[1]

    def test_issue_kickoff_and_membership_cache_last_one_scan(self):
        self.issue["user"]["login"] = "ALIce"
        self.comments = [command("general guidance", "alice")]
        item, = self.work()
        self.assertEqual(item["action"], "start-triage")
        self.assertEqual(item["operator"], {"actor": "ALIce", "ts": AT})
        self.add.assert_called_once_with(REPO, 1, scan.QUEUED)
        self.assertEqual(self.lookups, ["alice"])
        self.active.remove("alice")
        self.assertFalse(self.work(scan.QUEUED))
        self.issue["user"]["login"] = "Aethen22"
        self.assertFalse(self.work())
        self.add.assert_called_with(REPO, 1, scan.WAIT_ACCEPT)
        self.comments = [command(CONFIG["accept_phrase"], "BOB")]
        item, = self.work(scan.WAIT_ACCEPT)
        self.assertEqual(item["action"], "kickoff->triage")
        self.assertEqual(item["operator"]["actor"], "BOB")

    def test_existing_labels_and_later_pages_do_not_bypass_team_rules(self):
        issues = [dict(self.issue, number=n, user={"login": actor}, labels=[{"name": "bug"}])
                  for n, actor in [(1, "Alice"), (2, "outside")]]
        pages = "\n".join(json.dumps([row]) for row in issues)
        with patch.object(scan, "run", side_effect=lambda args, **kw: (
                (True, pages) if len(args) > 3 and args[3].endswith("/issues") else self.gh(args))):
            _, work = scan.scan_issues(CONFIG, [REPO], {})
        self.assertEqual([(i["number"], i["action"]) for i in work], [(1, "start-triage")])
        self.assertIn("bug", work[0]["labels"])
        self.add.assert_called_with(REPO, 2, scan.WAIT_ACCEPT)

    def test_gate_labels_comments_and_bot_ordering(self):
        self.events = [label(scan.APPROVE_TRIAGE)]
        phase = "factory:awaiting-approval"
        self.comments = [command("report\n" + scan.BOT_MARKER, at=AT)]
        self.assertFalse(self.work(phase, scan.APPROVE_TRIAGE))
        self.comments += [command("factory: approve triage", at=LATER)]
        item, = self.work(phase, scan.APPROVE_TRIAGE)
        self.assertEqual(item["action"], "approve-triage->spec")
        self.assertEqual(item["operator"], {"actor": "Alice", "ts": LATER})
        self.comments = []
        item, = self.work(phase, scan.APPROVE_TRIAGE)
        self.assertEqual(item["operator"], {"actor": "Bob", "ts": AT})
        self.events += [label(scan.APPROVE_TRIAGE, "outside", LATER)]
        self.assertFalse(self.work(phase, scan.APPROVE_TRIAGE))
        self.comments = [command("factory: approve spec")]
        self.assertEqual(self.work("factory:spec-approval")[0]["action"], "approve-spec->coding")

    def test_commands_guidance_and_revoked_pending_revision(self):
        phase = "factory:spec-approval"
        for text, action in (("factory: rerun spec: note", "rerun-spec"), ("factory: abort", "abort"),
                             ("factory: revise spec: note", "revise-spec")):
            for actor in ("outside", "Aethen22"):
                self.comments = [command(text, actor)]
                self.assertFalse(self.work(phase))
            self.comments = [command(text + "\n" + scan.BOT_MARKER)]
            self.assertFalse(self.work(phase))
            self.comments = [command(text)]
            ledger = {}
            item, = self.work(phase, ledger=ledger)
            self.assertEqual(item["action"], action)
            self.assertEqual(item["operator"]["actor"], "Alice")
        item["handoff"] = 1
        self.assertTrue(scan._handoff_current(CONFIG, item, ledger))
        self.active.remove("alice")
        self.assertFalse(scan._handoff_current(CONFIG, item, ledger))
        self.assertFalse(scan.launch_fresh(CONFIG, item, ledger)[0])
        self.add.assert_not_called()
        self.comments = [command("member", "Bob"), command("revoked"), command("bot\n" + scan.PING_MARKER)]
        self.assertEqual(scan.latest_owner_comment(REPO, 1, scan.operator_check(CONFIG)), "member")
        self.events = [label(CONFIG["abort_label"])]
        self.assertEqual(self.work(phase, CONFIG["abort_label"])[0]["action"], "abort")

    def test_draft_creator_rechecked_at_handoff(self):
        cards = [{"type": "DRAFT_ISSUE", "creator": {"login": name}, "id": name, "createdAt": AT}
                 for name in ("Alice", "Aethen22", "outside")]
        projects = {"nodes": [{"number": 1, "items": {"nodes": cards}}]}
        result = {"data": {"organization": {"projectsV2": projects}}}
        with patch.object(scan, "graphql", return_value=(True, result)):
            item, = scan.scan_projects(CONFIG, {})[1]
            self.assertEqual(item["operator"], {"actor": "Alice", "ts": AT})
            item["handoff"] = 1
            self.assertTrue(scan._handoff_current(CONFIG, item, {}))
            self.active.clear()
            self.assertFalse(scan._handoff_current(CONFIG, item, {}))

    def test_merge_rechecks_the_actual_approver(self):
        self.events = [label(scan.APPROVE_MERGE)]
        self.comments = [command("factory: approve merge", at=LATER)]
        item, = self.work(scan.READY_TO_MERGE, scan.APPROVE_MERGE)
        self.assertEqual(item["operator"], {"actor": "Alice", "ts": LATER})
        self.active.clear()
        ok, reason = scan.merge_stage(CONFIG, item, {})
        self.assertFalse(ok)
        self.assertIn("operator", reason)
        self.active.add("alice")
        meta = {}
        self.assertTrue(scan.merge_gate(CONFIG, REPO, 1, item["labels"], meta=meta)[0])
        self.assertEqual(meta, {"actor": "Alice", "ts": LATER})
        self.comments.append(command("report\n" + scan.BOT_MARKER, at=LATER))
        self.assertFalse(scan.merge_gate(CONFIG, REPO, 1, item["labels"])[0])

    def test_unavailable_membership_never_falls_back_to_the_worker(self):
        for response in ((False, "403"), (False, "404"), (False, "rate limit"), (False, "timeout"),
                         (True, None), (True, []), (True, {"state": True})):
            with self.subTest(response=response), patch.object(scan, "run", return_value=response), \
                    redirect_stderr(io.StringIO()) as stderr:
                self.assertFalse(scan._is_operator("Aethen22", scan.operator_check(CONFIG)))
                self.assertIn("OPERATOR-ERROR", stderr.getvalue())

    def test_worker_account_is_separate_even_if_team_config_is_missing(self):
        config = dict(CONFIG, worker_login="publisher")
        self.assertEqual(scan.factory_config.worker_login(config), "publisher")
        config.pop("operator_team")
        self.assertFalse(scan._is_operator("publisher", scan.operator_check(config)))
        self.assertFalse(scan._is_operator("Aethen22", scan.operator_check(config)))

    def test_human_cannot_supply_a_worker_verdict(self):
        self.comments = [{"id": 77, "created_at": AT}]
        for actor, expected in (("Alice", [77]), ("", [77]), ("Aethen22", [])):
            report = command("Factory verdict: 77 withdrawn\n" + scan.BOT_MARKER, actor, LATER)
            with patch.object(scan, "_api_rows", return_value=[report]):
                ok, pending, evidence = scan._finding_ids(CONFIG, REPO, 7, self.comments,
                                                          {"run_started_at": AT})
            self.assertTrue(ok)
            self.assertEqual(pending, expected)
            self.assertEqual(evidence.delivered, not expected)
