"""Tests for #45 S1/S4: logs/ and docs/specs/ are local-only - ignored, untracked, and never
sync surface.

Run from the repo root: python -m unittest discover -s tests
"""
import os
import tempfile
import unittest

try:
    from test_sync_runtime import ROOT, git, make_repo, run_sync
except ImportError:                                  # imported as tests.test_file_hygiene
    from tests.test_sync_runtime import ROOT, git, make_repo, run_sync

GITIGNORE = open(os.path.join(ROOT, ".gitignore"), encoding="utf-8").read()


class IgnoreInventoryTest(unittest.TestCase):
    def test_gitignore_covers_local_only_dirs(self):
        lines = GITIGNORE.splitlines()
        for entry in ("logs/", "docs/specs/", "state/", "runs/"):
            self.assertIn(entry, lines, f".gitignore must ignore {entry}")

    def test_branch_tracks_nothing_under_logs_or_docs_specs(self):
        listed = git(ROOT, "ls-files").splitlines()
        bad = [f for f in listed if f.startswith("logs/") or f.startswith("docs/specs/")]
        self.assertEqual(bad, [], f"still tracked: {bad}")
        self.assertIn("docs/HOWTO.md", listed)      # docs/ itself stays tracked

    def test_a_new_log_or_spec_never_reaches_the_index(self):
        tmp = tempfile.mkdtemp(prefix="fsf-hygiene45-")
        repo = make_repo(tmp)
        with open(os.path.join(repo, ".gitignore"), "w", encoding="utf-8") as fh:
            fh.write(GITIGNORE)
        git(repo, "add", ".gitignore")
        git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "ignore")
        os.makedirs(os.path.join(repo, "logs"), exist_ok=True)
        os.makedirs(os.path.join(repo, "docs", "specs"), exist_ok=True)
        with open(os.path.join(repo, "logs", "progress.jsonl"), "w", encoding="utf-8") as fh:
            fh.write('{"kind":"tick"}\n')
        with open(os.path.join(repo, "docs", "specs", "issue-9.md"), "w", encoding="utf-8") as fh:
            fh.write("# spec\n")
        git(repo, "add", "-A")
        listed = git(repo, "ls-files").splitlines()
        self.assertFalse([f for f in listed if f.startswith("logs/") or f.startswith("docs/specs/")])
        self.assertTrue(os.path.isfile(os.path.join(repo, "logs", "progress.jsonl")))
        self.assertTrue(os.path.isfile(os.path.join(repo, "docs", "specs", "issue-9.md")))
        self.assertEqual(git(repo, "status", "--porcelain"), "")

    def test_untrack_keeps_local_files_and_leaves_the_tree_clean(self):
        tmp = tempfile.mkdtemp(prefix="fsf-hygiene45u-")
        repo = make_repo(tmp)
        os.makedirs(os.path.join(repo, "logs"), exist_ok=True)
        os.makedirs(os.path.join(repo, "docs", "specs"), exist_ok=True)
        for path in ("logs/progress.jsonl", "docs/specs/issue-9.md"):
            with open(os.path.join(repo, *path.split("/")), "w", encoding="utf-8") as fh:
                fh.write("local content\n")
        git(repo, "-c", "core.autocrlf=false", "add", "-f", "logs/progress.jsonl",
            "docs/specs/issue-9.md")
        git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "tracked")
        with open(os.path.join(repo, ".gitignore"), "w", encoding="utf-8") as fh:
            fh.write(GITIGNORE)
        git(repo, "add", ".gitignore")
        git(repo, "rm", "-q", "--cached", "logs/progress.jsonl", "docs/specs/issue-9.md")
        self.assertTrue(os.path.isfile(os.path.join(repo, "logs", "progress.jsonl")))
        self.assertTrue(os.path.isfile(os.path.join(repo, "docs", "specs", "issue-9.md")))
        self.assertNotIn("logs/progress.jsonl", git(repo, "ls-files").splitlines())
        git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "untrack")
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        self.assertEqual(open(os.path.join(repo, "logs", "progress.jsonl"),
                              encoding="utf-8").read(), "local content\n")

    def test_sync_check_reports_nothing_for_ignored_paths(self):
        tmp = tempfile.mkdtemp(prefix="fsf-hygiene45s-")
        repo = make_repo(tmp)
        with open(os.path.join(repo, ".gitignore"), "w", encoding="utf-8") as fh:
            fh.write(GITIGNORE)
        git(repo, "add", ".gitignore")
        git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "ignore")
        os.makedirs(os.path.join(repo, "logs"), exist_ok=True)
        os.makedirs(os.path.join(repo, "docs", "specs"), exist_ok=True)
        for path in ("logs/progress.jsonl", "docs/specs/issue-9.md"):
            with open(os.path.join(repo, *path.split("/")), "w", encoding="utf-8") as fh:
                fh.write("local only\n")
        p, _env = run_sync(repo, tmp, ["--check"])
        self.assertEqual(p.returncode, 0, (p.stderr or p.stdout).decode("utf-8", "replace"))
        out = (p.stdout or b"").decode("utf-8", "replace")
        self.assertNotIn("logs/", out)
        self.assertNotIn("docs/specs/", out)


if __name__ == "__main__":
    unittest.main()
