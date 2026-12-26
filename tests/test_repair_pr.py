"""No network: private bare origin, two clones, and only GitHub identity stubbed."""
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_sync_runtime import ROOT, _load, git

repair = _load("repair_pr", os.path.join(ROOT, "scripts", "repair-pr.py"))
REPO = "owner/demo"
BRANCH = "factory-demo-7"


class RepairIdentityTest(unittest.TestCase):
    def test_cli_passes_command_separately(self):
        argv = ["repair-pr.py", "start", REPO, "7", "9", "--", "python", "-m", "unittest"]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(repair, "repair", return_value="") as call:
            self.assertEqual(repair.main(), 0)
            self.assertEqual(call.call_args.kwargs["tests"], argv[6:])

    def test_reject_ambiguous_push_and_fork(self):
        with mock.patch.object(repair, "git", side_effect=["git@github.com:owner/demo.git", "other"]):
            with self.assertRaises(repair.Stop):
                repair.verify_origin(REPO)
        with mock.patch.object(subprocess, "run") as run:
            run.return_value.stdout = b'{"state":"OPEN","isCrossRepository":true}'
            with self.assertRaises(repair.Stop):
                repair.github_head(REPO, 9, BRANCH)


class RepairTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fsf-repair-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.origin, self.worker, self.writer = [self.root / p for p in ("bare", "worker", "writer")]
        git(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        for path in (self.writer, self.worker):
            git(self.root, "clone", "-q", str(self.origin), str(path))
            git(path, "config", "user.name", "tester")
            git(path, "config", "user.email", "tester@example.org")
            if path == self.writer:
                self.commit(path, "file", "base")
                git(path, "push", "origin", "main")
        git(self.worker, "switch", "-c", BRANCH)
        self.commit(self.worker, "file", "one")
        self.commit(self.worker, "second", "two")
        git(self.worker, "push", "origin", BRANCH)
        self.h = self.tip(BRANCH)
        self.tests = [sys.executable, "--version"]
        self.enterContext(contextlib.chdir(self.worker))
        self.check_origin = self.enterContext(mock.patch.object(repair, "verify_origin"))
        self.head = self.enterContext(mock.patch.object(repair, "github_head", side_effect=lambda *a: self.tip(BRANCH)))

    def tip(self, branch):
        return git(self.origin, "rev-parse", "refs/heads/" + branch)

    def commit(self, path, file, text):
        (path / file).write_text(text + "\n")
        git(path, "add", file)
        git(path, "commit", "-q", "-m", text)

    def advance(self, conflict=False):
        self.commit(self.writer, "file" if conflict else "other", "upstream")
        git(self.writer, "push", "origin", "main")
        self.b = self.tip("main")
        self.assertNotEqual(self.b, git(self.worker, "rev-parse", "origin/main"))

    def run_repair(self, mode="start"):
        return repair.repair(REPO, 7, 9, mode, self.tests)

    def test_multi_commit_refresh_and_verified_lease(self):
        self.advance()
        with mock.patch.object(repair, "git", wraps=repair.git) as calls:
            evidence = self.run_repair()
        n = self.tip(BRANCH)
        self.assertNotEqual(self.h, n)
        self.assertIn(f"H={self.h} B={self.b} N={n}", evidence)
        self.assertIn("Tests passed:", evidence)
        self.assertEqual(self.b, self.tip("main"))
        self.assertEqual(git(self.worker, "log", "--format=%s", f"{self.b}..HEAD"), "two\none")
        self.assertEqual(git(self.worker, "rev-parse", "HEAD~2"), self.b)
        ref = "refs/heads/" + BRANCH
        self.assertEqual([c.args for c in calls.call_args_list if c.args[0] == "push"],
                         [("push", f"--force-with-lease={ref}:{self.h}", "origin", f"HEAD:{ref}")])

    def test_conflict_can_be_resolved_or_aborted(self):
        self.advance(True)
        with self.assertRaisesRegex(repair.Stop, "file"):
            self.run_repair()
        self.assertIn("file", self.run_repair("abort"))
        self.assertEqual(git(self.worker, "rev-parse", "HEAD"), self.h)
        with self.assertRaisesRegex(repair.Stop, "file"):
            self.run_repair()
        Path("file").write_text("combined resolution\n")
        git(self.worker, "add", "file")
        self.run_repair("continue")
        self.assertEqual(git(self.origin, "show", f"{BRANCH}:file"), "combined resolution")
        self.assertEqual(self.tip("main"), self.b)

    def test_continue_rejects_a_substituted_test_command(self):
        """The argv pinned at start is the suite the reviewer approved; a trivial
        passing substitute must never publish while the real suite never ran."""
        self.advance(True)
        failing = [sys.executable, "-c", "raise SystemExit(1)"]
        with self.assertRaisesRegex(repair.Stop, "file"):
            repair.repair(REPO, 7, 9, "start", failing)
        Path("file").write_text("combined resolution\n")
        git(self.worker, "add", "file")
        with self.assertRaisesRegex(repair.Stop, "pinned"):
            repair.repair(REPO, 7, 9, "continue", self.tests)
        record = Path(git(self.worker, "rev-parse", "--absolute-git-dir")) / "factory-repair.json"
        self.assertEqual(json.loads(record.read_text(encoding="utf-8"))["tests"], failing)
        self.assertEqual(self.tip(BRANCH), self.h)

    def test_writer_after_final_check_is_protected_by_original_lease(self):
        self.advance()
        git(self.writer, "fetch", "origin")
        git(self.writer, "switch", BRANCH)
        self.commit(self.writer, "writer", "competing change")
        real = repair.git

        def race(*args):
            if args[0] == "push":
                git(self.writer, "push", "origin", BRANCH)
            return real(*args)

        with mock.patch.object(repair, "git", side_effect=race), self.assertRaisesRegex(repair.Stop, "push failed"):
            self.run_repair()
        self.assertEqual(self.tip(BRANCH), git(self.writer, "rev-parse", "HEAD"))
        self.assertEqual(self.tip("main"), self.b)

    def test_failing_tests_never_publish(self):
        self.advance()
        self.tests = [sys.executable, "absent-test-file.py"]
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_repair()
        self.assertEqual(self.tip(BRANCH), self.h)
        self.assertEqual(self.tip("main"), self.b)

    def test_missing_remote_main_not_hidden_by_tracking_ref(self):
        git(self.origin, "update-ref", "-d", "refs/heads/main")
        with self.assertRaisesRegex(repair.Stop, "fetch failed"):
            self.run_repair()
        self.assertEqual(self.tip(BRANCH), self.h)

    def test_dirty_and_mismatched_head_are_not_discarded(self):
        Path("mine").write_text("keep")
        with self.assertRaisesRegex(repair.Stop, "dirty"):
            self.run_repair()
        self.assertEqual(Path("mine").read_text(), "keep")
        Path("mine").unlink()
        self.head.side_effect = lambda *a: "0" * 40
        with self.assertRaisesRegex(repair.Stop, "differs"):
            self.run_repair()
        self.assertEqual(self.tip(BRANCH), self.h)
