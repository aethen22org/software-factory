"""Adversarial #45 regressions. Only fixture repositories and local bare origins."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from tests.test_cleanup_gates import (BRANCH, CFG, ITEM, KEY, ORIGIN, ROOT, SAFE, git, hygiene,
                                      item_clone, make_repo, offline, run_plan, seed)


class ResourceSafetyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fsf-safety-")
        self.addCleanup(tmp.cleanup)
        self.control = make_repo(tmp.name)
        self.clone, self.wt, self.bare = item_clone(tmp.name)
        self.loc, self.out, self.stamp, self.spec = seed(tmp.name, self.control, self.wt)
        self.ledger = Path(self.loc["ledger"])
        self.entry = hygiene._read(self.ledger)[KEY]
        self.tip = git(self.clone, "rev-parse", BRANCH)
        self.pr = {"state": "MERGED", "number": 7, "isCrossRepository": False,
                   "baseRefName": "main", "headRefName": BRANCH, "headRefOid": self.tip}

    def assert_kept(self, **kwargs):
        before = self.ledger.read_bytes()
        result = run_plan(self.loc, True, **kwargs)
        for field in ("ledger_purged", "files_removed", "worktrees_removed", "clones_removed",
                      "branches_local", "branches_remote"):
            self.assertEqual(result["counts"][field], 0, result)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertTrue(Path(self.out).exists() and Path(self.stamp).exists())

    def test_exact_registered_worktree_only_and_no_recursive_fallback(self):
        for target in (self.control, self.clone, self.loc["runs"], self.loc["state"]):
            hygiene.factory_config.save_json(self.ledger, {KEY: dict(self.entry, worktree=target)})
            self.assert_kept()
            self.assertTrue(Path(target).is_dir())
        hygiene.factory_config.save_json(self.ledger, {KEY: self.entry})
        with mock.patch.object(hygiene._scan(), "_registered_worktree", return_value=False):
            self.assert_kept()
        result = run_plan(self.loc, True, refuse="remove")
        self.assertEqual(result["counts"]["blocked"], 1)
        self.assertEqual(result["counts"]["worktrees_removed"], 0)
        self.assertTrue(Path(self.wt).is_dir() and Path(self.spec).exists())
        self.assertIn(KEY, hygiene._read(self.ledger))

    def test_worktree_gone_cannot_select_same_number_in_control_plane(self):
        git(self.clone, "worktree", "remove", "--force", self.wt)
        spec = Path(self.control, "docs", "specs", "issue-9.md")
        spec.parent.mkdir(parents=True)
        spec.write_text("control plane spec")
        result = run_plan(self.loc, True)
        self.assertEqual(result["counts"]["files_removed"], 2, result)
        self.assertEqual(spec.read_text(), "control plane spec")

    def test_terminal_marker_never_short_circuits_live_or_outstanding_work(self):
        for change in ({"phase": "blocked"}, {"phase": "escalated"}, {"thread_ids": [42]},
                       {"lock": "factory:working-review"}, {"landing": {"pr": 7}},
                       {"run_out": self.out}, {"pid": None}, {"windows_pids": [456]},
                       {"attempt_pids": {"coding-1": 456}}):
            with self.subTest(change=change):
                hygiene.factory_config.save_json(self.ledger, {KEY: dict(self.entry, **change)})
                self.assert_kept()
        hygiene.factory_config.save_json(self.ledger, {KEY: self.entry})
        for name in ("working-coding", "blocked", "escalated"):
            self.assert_kept(labels=["factory:done", f"factory:{name}"])
        pid = Path(self.loc["state"], SAFE + "-coding-1.pid")
        pid.write_text("456")
        self.assert_kept()
        pid.unlink()
        hygiene.factory_config.save_json(self.ledger, {KEY: self.entry, ITEM + "#95":
            {"phase": "review", "pid": 456, "run_out": self.out, "thread_ids": ["F1"]}})
        self.assert_kept()

    def test_open_unreadable_mismatched_or_unresolved_pr_blocks_deletion(self):
        self.assert_kept(pulls=[[], [{"state": "open", "number": 8}]])
        self.assert_kept(pulls="broken")
        hygiene.factory_config.save_json(self.ledger, {KEY: dict(self.entry, pr=7)})
        for data in (None, dict(self.pr, state="OPEN"), dict(self.pr, isCrossRepository=True),
                     dict(self.pr, headRefName="another"), dict(self.pr, baseRefName="release")):
            self.assert_kept(pr=data)
        self.assert_kept(pr=self.pr, inline=[{"id": 88, "body": "Please fix", "created_at": "2026-01-01T00:00:00Z"}])
        self.assert_kept(pr=self.pr, reviews=[{"body": "Factory findings: F1 a:1\n<!-- factory-bot -->",
                                              "submitted_at": "2026-01-01T00:00:00Z"}])

    def test_only_one_later_owner_report_for_the_merged_pr_can_retire_inline_ids(self):
        hygiene.factory_config.save_json(self.ledger, {KEY: dict(self.entry, pr=7)})
        inline = [{"id": 9001, "body": "Check this", "created_at": "2026-01-01T00:00:01Z"}]
        body = (f"Factory adversary: N={self.tip}\nAttempt 2: PR #7\nFactory findings:\n"
                f"Factory head: {self.tip}\nFactory verdict: 9001 withdrawn\n"
                "The reproduction uses a different branch.\n<!-- factory-bot -->")
        review = {"state": "COMMENTED", "user": {"login": "Aethen22"}, "commit_id": self.tip,
                  "submitted_at": "2026-01-01T00:00:02Z", "body": body}
        for change in ({"user": {"login": "other"}}, {"commit_id": "b" * 40}, {"state": "DISMISSED"},
                       {"submitted_at": inline[0]["created_at"]}, {"body": body.replace("#7", "#8")},
                       {"body": body.replace("N=" + self.tip, "N=" + "b" * 40)},
                       {"body": "Factory verdict: 9001 withdrawn\n<!-- factory-bot -->"},
                       {"body": body.replace("The reproduction uses a different branch.\n", "")},
                       {"body": body.replace("Factory findings:", "Factory findings: ???")},
                       {"body": body.replace("withdrawn", "deferred")}):
            with self.subTest(change=change):
                self.assert_kept(pr=self.pr, inline=inline, reviews=[dict(review, **change)])
        self.assert_kept(pr=self.pr, inline=[dict(inline[0], in_reply_to_id=9002)], reviews=[])
        self.assert_kept(pr=self.pr, inline=inline + [dict(inline[0], id=9002)], reviews=[review])
        with offline(pr=self.pr, inline=inline, reviews=[review]):
            result = hygiene.plan(self.loc, dict(CFG, gate_owner="other"), apply=True)
        self.assertEqual(result["counts"]["ledger_purged"], 0, result)
        result = run_plan(self.loc, True, pr=self.pr, inline=inline, reviews=[review])
        self.assertEqual(result["counts"]["ledger_purged"], 1, result)

    def test_terminal_ledger_is_not_done_or_permission_to_discard_a_checkout(self):
        hygiene.factory_config.save_json(self.ledger, {KEY: dict(self.entry, phase="terminal", merge_sha=self.tip)})
        for labels in ([], ["factory:coding"], ["factory:done", "factory:coding"]):
            self.assert_kept(labels=labels)
        self.assertTrue(Path(self.wt).is_dir() and Path(self.clone).is_dir())

    def test_pending_only_peer_protects_shared_transcript_and_clone(self):
        path = Path(self.loc["state"], "pending.json")
        other = {"key": ITEM + "#95", "handoff": 1, "pid": 456}
        for peer in (dict(other, run_out=self.out), other, other["key"],
                     dict(other, key="aethen22org/else#2", run_out=self.out),
                     dict(other, key="aethen22org/else#2", worktree=self.wt)):
            doc = {"work": [peer]}
            hygiene.factory_config.save_json(path, doc)
            self.assert_kept()
            self.assertTrue(Path(self.clone).is_dir())
            self.assertEqual(hygiene._read(path), doc)

    def test_pid_replaced_during_locked_git_reads_preserves_every_resource(self):
        pid = Path(self.loc["state"], SAFE + "-coding-1.pid")
        plan = hygiene.resources.branch_plan
        for replacement in ("456", "123"):
            pid.write_text("123")
            calls = []

            def replace(*args, **kwargs):
                proof = plan(*args, **kwargs)
                calls.append(proof)
                if len(calls) == 2:
                    new = pid.with_suffix(".new")
                    new.write_text(replacement)
                    new.replace(pid)
                return proof

            with mock.patch.object(hygiene.resources, "branch_plan", replace):
                self.assert_kept()
            self.assertEqual(len(calls), 2)
            self.assertEqual(pid.read_text(), replacement)
            self.assertEqual(git(self.bare, "rev-parse", BRANCH), self.tip)
            self.assertTrue(Path(self.wt).is_dir())

    def test_pid_becoming_live_before_unlink_is_not_discarded(self):
        pid = Path(self.loc["state"], SAFE + "-coding-1.pid")
        pid.write_text("123")
        delete = hygiene.resources.delete_local

        def late_change(*args):
            result = delete(*args)
            pid.write_text("456")
            return result

        with mock.patch.object(hygiene.resources, "delete_local", late_change):
            result = run_plan(self.loc, True)
        self.assertEqual(result["counts"]["ledger_purged"], 0, result)
        self.assertEqual(pid.read_text(), "456")
        self.assertTrue(Path(self.out).is_file() and Path(self.clone).is_dir())

    def test_registered_worktree_with_unpublished_or_unowned_work_is_not_disposable(self):
        git(self.wt, "switch", "-c", "unrelated")
        self.assert_kept()
        git(self.wt, "switch", "--detach")
        git(self.wt, "-c", "user.name=test", "-c", "user.email=t@example.com",
            "commit", "-q", "--allow-empty", "-m", "only copy")
        self.assert_kept()
        self.assertNotEqual(git(self.wt, "rev-parse", "HEAD"), self.tip)
        git(self.wt, "switch", BRANCH)
        tracked = Path(self.wt, "file.txt")
        tracked.write_bytes(b"not published\n")
        self.assert_kept()
        git(self.wt, "add", "file.txt")
        self.assert_kept()
        git(self.wt, "restore", "--source=HEAD", "--staged", "--worktree", "file.txt")
        Path(self.wt, "docs/specs/notes.md").write_text("unrelated")
        self.assert_kept()
        self.assertEqual(git(self.bare, "rev-parse", BRANCH), self.tip)

    def test_only_the_item_spec_is_exempt_even_when_the_directory_is_ignored(self):
        with Path(self.clone, ".git/info/exclude").open("a", encoding="utf-8") as fh:
            fh.write("\ndocs/specs/\n")
        result = run_plan(self.loc, False)
        self.assertEqual(result["counts"]["worktrees_removed"], 1, result)
        Path(self.wt, "docs/specs/notes.md").write_text("unrelated")
        self.assert_kept()

    def test_new_pid_during_clone_reads_preserves_inventory_and_clone(self):
        pid = Path(self.loc["state"], SAFE + "-coding-1.pid")
        calls = []

        def lookup(repo):
            calls.append(repo)
            if len(calls) == 2:
                pid.write_text("456")
            return False

        with offline(), mock.patch.object(hygiene.resources, "repo_open_items", lookup):
            result = hygiene.plan(self.loc, CFG, apply=True)
        self.assertEqual(result["counts"]["clones_removed"], 0, result)
        self.assertIn(KEY, hygiene._read(self.ledger))
        self.assertTrue(Path(self.clone).is_dir())
        self.assertEqual(pid.read_text(), "456")

    def test_late_worktree_edit_after_remote_read_is_kept_before_branch_deletion(self):
        plan = hygiene.resources.branch_plan
        calls = []

        def edit(*args, **kwargs):
            proof = plan(*args, **kwargs)
            calls.append(proof)
            if len(calls) == 2:
                Path(self.wt, "local-note.txt").write_text("unpublished")
            return proof

        with mock.patch.object(hygiene.resources, "branch_plan", edit):
            self.assert_kept()
        self.assertEqual(git(self.bare, "rev-parse", BRANCH), self.tip)
        self.assertEqual(Path(self.wt, "local-note.txt").read_text(), "unpublished")

    def test_hidden_index_edits_in_worktree_and_clone_are_not_clean(self):
        for flag in ("skip-worktree", "assume-unchanged"):
            git(self.wt, "update-index", "--" + flag, "file.txt")
            Path(self.wt, "file.txt").write_bytes(b"hidden work\n")
            self.assert_kept()
            git(self.wt, "update-index", "--no-" + flag, "file.txt")
            git(self.wt, "restore", "file.txt")
        calls = []

        def lookup(repo):
            calls.append(repo)
            if len(calls) == 2:
                git(self.clone, "update-index", "--skip-worktree", "file.txt")
                Path(self.clone, "file.txt").write_bytes(b"hidden work\n")
                self.assertEqual(git(self.clone, "status", "--porcelain"), "")
            return False

        with offline(), mock.patch.object(hygiene.resources, "repo_open_items", lookup):
            result = hygiene.plan(self.loc, CFG, apply=True)
        self.assertEqual(result["counts"]["clones_removed"], 0, result)
        self.assertEqual(Path(self.clone, "file.txt").read_bytes(), b"hidden work\n")
        self.assertIn(KEY, hygiene._read(self.ledger))

    def test_assume_unchanged_in_quarantine_restores_the_checkout(self):
        check = hygiene.resources._clone_state

        def edit(path, *args):
            if path.name == "checkout":
                git(path, "update-index", "--assume-unchanged", "file.txt")
                (path / "file.txt").write_bytes(b"changed in quarantine\n")
            return check(path, *args)

        with mock.patch.object(hygiene.resources, "_clone_state", edit):
            result = run_plan(self.loc, True)
        self.assertEqual(result["counts"]["ledger_purged"], 0, result)
        self.assertEqual(Path(self.clone, "file.txt").read_bytes(), b"changed in quarantine\n")

    def test_default_and_newer_unmerged_remote_oid_are_not_deleted(self):
        git(self.bare, "symbolic-ref", "HEAD", "refs/heads/" + BRANCH)
        self.assert_kept()
        git(self.bare, "symbolic-ref", "HEAD", "refs/heads/main")
        git(self.clone, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "new")
        new = git(self.clone, "rev-parse", "HEAD")
        git(self.clone, "push", "origin", "HEAD:" + BRANCH)
        self.assert_kept()
        self.assertEqual(git(self.bare, "rev-parse", BRANCH), new)
        self.assertEqual(git(self.clone, "rev-parse", BRANCH), self.tip)
        with self.assertRaises(hygiene.Blocked):
            hygiene.resources.delete_remote(self.clone, "refs/heads/" + BRANCH, self.tip, True)
        self.assertEqual(git(self.bare, "rev-parse", BRANCH), new)

    def test_both_origins_exact_or_no_branch_writes(self):
        self.assert_kept(origin=ORIGIN + "-suffix")
        self.assert_kept(push_url=ORIGIN.replace("aethen22org", "other-org"))
        self.assert_kept(refuse="ls-remote")
        self.loc["local_root"] = self.loc["state"]
        self.assert_kept()

    def test_unmerged_local_work_and_later_page_open_issue_keep_clone(self):
        with offline(issues=[[], [{"labels": [{"name": "factory:coding"}]}]]) as calls:
            plan = hygiene.plan(self.loc, CFG)
        self.assertEqual(plan["counts"]["clones_removed"], 0)
        self.assertTrue(any("--paginate" in a and "/issues?" in a[-1] for a in calls))
        git(self.clone, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "local-only")
        result = run_plan(self.loc, True)
        self.assertEqual(result["counts"]["clones_removed"], 0)
        self.assertTrue(Path(self.clone).exists())

    def test_missing_refs_not_counted_and_preview_matches_apply(self):
        git(self.clone, "push", "origin", "--delete", BRANCH)
        git(self.wt, "switch", "--detach")
        git(self.clone, "branch", "-d", BRANCH)
        dry = run_plan(self.loc, False)["counts"]
        self.assertEqual(dry["branches_remote"], 0)
        self.assertEqual(dry["branches_local"], 0)
        self.assertEqual(dry["ledger_purged"], 1)
        self.assertEqual(dry, run_plan(self.loc, True)["counts"])


class DailyBoundaryTest(unittest.TestCase):
    def test_daily_preview_keeps_undated_rows_and_normalizes_naive_utc(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            progress = root / "progress.jsonl"
            recent = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            rows = [json.dumps({"kind": "tick", "ts": ts}) for ts in
                    (None, "not-a-date", 123, recent, "2000-01-01T00:00:00")]
            progress.write_text("\n".join(rows + ["null", "not json"]) + "\n", encoding="utf-8")
            before = progress.read_bytes()
            config = root / "config.yaml"
            config.write_text("gate_owner: test\nretention_days: 1\n")
            env = dict(os.environ, FACTORY_CONFIG=str(config), FACTORY_REPO=tmp, FACTORY_PROGRESS=str(progress),
                       FACTORY_LEDGER=str(root / "ledger.json"), HERMES_HOME=str(root / "fixture-home"), PATH=tmp)
            proc = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "daily-review.py"),
                                   "--hours", "24", "--cleanup", "dry"], env=env, cwd=tmp, capture_output=True)
            self.assertIn(b"events=1 ticks=1", proc.stdout, proc.stderr)
            self.assertIn(b"cleanup mode=dry", proc.stdout)
            self.assertIn(b"logs_purged=1", proc.stdout)
            self.assertEqual(progress.read_bytes(), before)
            self.assertEqual(hygiene.purge_log(progress, 1, apply=True), (6, 1))
            self.assertEqual(progress.read_text().splitlines(), rows[:-1] + ["null", "not json"])

    def test_card_must_still_be_done_on_the_right_project(self):
        key = "project:aethen22org/1/card/TEST"
        scan = hygiene._scan()
        ledger = {key: {"pid": 123, "card_status": "building"}}
        node = {"id": "TEST", "isArchived": False, "status": {"name": "Done"},
                "project": {"number": 1, "owner": {"login": "aethen22org"}}}
        data = {"data": {"organization": {"projectsV2": {"nodes": [{"number": 1,
                "items": {"nodes": [node]}}]}}}}
        with mock.patch.object(scan, "graphql", return_value=(True, data)):
            scan.scan_projects(CFG, ledger)
        self.assertEqual(ledger[key]["card_status"], "done")
        with mock.patch.object(scan, "graphql", return_value=(True, {"data": {"node": node}})):
            hygiene.card_terminal(key, CFG)
            node["status"]["name"] = "Building"
            with self.assertRaises(hygiene.Keep):
                hygiene.card_terminal(key, CFG)

    def test_daily_preview_keeps_seeded_report_and_worker_apply_refuses_before_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = root / "runs" / "wt-fixture"
            worker.mkdir(parents=True)
            progress = root / "progress.jsonl"
            progress.write_text('{"ts":"2000-01-01T00:00:00Z","kind":"tick"}\n')
            report = root / "daily-report.json"
            report.write_bytes(b"unchanged")
            config = root / "config.yaml"
            config.write_text("gate_owner: test\ncleanup_mode: apply\n")
            env = dict(os.environ, FACTORY_CONFIG=str(config), FACTORY_REPO=tmp, FACTORY_LEDGER=str(root / "ledger.json"),
                       FACTORY_PROGRESS=str(progress), HERMES_HOME=str(root / "fixture-home"),
                       FACTORY_ORCHESTRATOR="1", FACTORY_DAILY="1", PYTHONDONTWRITEBYTECODE="1", PATH=tmp)
            env.pop("FACTORY_STAGE_WORKER", None)
            args = [sys.executable, os.path.join(ROOT, "scripts", "daily-review.py"), "--hours", "24"]
            before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
            for options in (["--cleanup", "apply"], [], ["--cleanup", "dry"]):
                proc = subprocess.run(args + options, env=env, cwd=worker, capture_output=True)
                if "dry" in options:
                    self.assertIn(b"cleanup mode=dry", proc.stdout, proc.stderr)
                    self.assertIn(b"logs_purged=1", proc.stdout)
                else:
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn(b"authority required", proc.stderr)
                self.assertEqual({p: p.read_bytes() for p in root.rglob("*") if p.is_file()}, before)


if __name__ == "__main__":
    unittest.main()
