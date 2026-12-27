"""Tests for #45 S3 cleanup gates: dry changes nothing; apply deletes only finished,
proven-merged work; anything in flight, dirty or mismatched is kept.

The item repo is a clone (C:/github/<name>) with its own bare origin, and the control plane
is a different directory, so "never delete repo_root" is a real assertion.

Run from the repo root: python -m unittest discover -s tests
"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

try:
    from test_sync_runtime import ROOT, _load, git, make_repo
except ImportError:                                  # imported as tests.test_cleanup_gates
    from tests.test_sync_runtime import ROOT, _load, git, make_repo

hygiene = _load("file_hygiene", os.path.join(ROOT, "scripts", "file_hygiene.py"))
ITEM = "aethen22org/other"
KEY = f"{ITEM}#9"
BRANCH = "factory-other-9"
SAFE = "aethen22org-other-9"


def item_clone(tmp, origin="bare", dirty=False, tracked_spec=False):
    """Clone of the item repo: main + a merged factory branch + a worktree of that branch."""
    clone = os.path.join(tmp, "other")
    os.makedirs(clone)
    git(clone, "init", "-q", "-b", "main")
    if origin == "bare":
        bare = os.path.join(tmp, "origin-item.git")
        git(tmp, "init", "-q", "--bare", bare)
        git(clone, "remote", "add", "origin", bare)
    else:
        git(clone, "remote", "add", "origin", f"https://github.com/{ITEM}")
    with open(os.path.join(clone, "file.txt"), "wb") as fh:
        fh.write(b"clean\n")
    git(clone, "add", "file.txt")
    git(clone, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "base")
    if origin == "bare":
        git(clone, "push", "-q", "origin", "main:main")
        git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
        git(clone, "fetch", "-q", "origin")
        git(clone, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git(clone, "checkout", "-q", "-b", BRANCH)
        with open(os.path.join(clone, "work.txt"), "wb") as fh:
            fh.write(b"merged work\n")
        git(clone, "add", "work.txt")
        git(clone, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "work")
        git(clone, "push", "-q", "origin", f"{BRANCH}:{BRANCH}")
        git(clone, "checkout", "-q", "main")
        git(clone, "merge", "-q", "--ff", BRANCH)
        git(clone, "push", "-q", "origin", "main:main")   # origin/main now contains the branch tip
    if tracked_spec:
        os.makedirs(os.path.join(clone, "docs", "specs"), exist_ok=True)
        with open(os.path.join(clone, "docs", "specs", "issue-9.md"), "wb") as fh:
            fh.write(b"tracked legacy spec\n")
        git(clone, "add", "docs/specs/issue-9.md")
        git(clone, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "spec")
    if dirty:
        with open(os.path.join(clone, "uncommitted.txt"), "wb") as fh:
            fh.write(b"wip\n")
    wt = os.path.join(tmp, "wt-item")
    if origin == "bare":
        git(clone, "worktree", "add", wt, BRANCH)
    return clone, wt, (bare if origin == "bare" else "")


def locations(tmp, repo_root):
    return {"repo_root": repo_root, "local_root": tmp,
            "ledger": os.path.join(tmp, "state", "ledger.json"),
            "progress": os.path.join(tmp, "logs", "progress.jsonl"),
            "state": os.path.join(tmp, "state"), "runs": os.path.join(tmp, "runs")}


def seed(tmp, repo_root, wt, key=KEY, branch=BRANCH, spec_local=True):
    """One terminal ledger entry plus its scratch: transcript, state stamp, untracked spec."""
    l = locations(tmp, repo_root)
    for path in (l["runs"], l["state"], os.path.dirname(l["progress"])):
        os.makedirs(path, exist_ok=True)
    transcript = os.path.join(l["runs"], f"{SAFE}-coding-1.out")
    with open(transcript, "w", encoding="utf-8") as fh:
        fh.write("done\nSession: x\n")
    scratch = os.path.join(l["state"], f"{SAFE}-spec-1.stamp")
    with open(scratch, "w", encoding="utf-8") as fh:
        fh.write("stamp\n")
    spec = os.path.join(wt, "docs", "specs", "issue-9.md") if wt else ""
    if spec_local and spec:
        os.makedirs(os.path.dirname(spec), exist_ok=True)
        with open(spec, "w", encoding="utf-8") as fh:
            fh.write("local spec\n")
    with open(os.path.join(l["state"], "pending.json"), "w", encoding="utf-8") as fh:
        json.dump({"work": [{"key": key}], "spawned": [], "popped": [],
                   "merges": [], "capped": [], "worktree_cleaned": []}, fh)
    entry = {"phase": "done", "merge_sha": "a" * 40, "pid": 123, "worktree": wt}
    if branch:
        entry["branch"] = branch
    with open(l["ledger"], "w", encoding="utf-8") as fh:
        json.dump({key: entry}, fh)
    with open(l["progress"], "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "kind": "tick"}) + "\n")
    return l, transcript, scratch, spec


def run_plan(l, apply, pid_state="dead"):
    with mock.patch.object(hygiene, "item_terminal", lambda *a: (True, "factory:done")), \
         mock.patch.object(hygiene, "pid_state", lambda pid: pid_state), \
         mock.patch.object(hygiene, "repo_open_items", lambda repo: False):
        return hygiene.plan(l, {"retention_days": 1}, apply=apply)


class CleanupGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-gates45-")
        self.control = make_repo(self.tmp)          # control plane, NOT the item repo
        self.clone, self.wt, self.bare = item_clone(self.tmp)
        self.l, self.transcript, self.scratch, self.spec = seed(self.tmp, self.control, self.wt)

    def test_dry_changes_nothing(self):
        before = {p: open(p, "rb").read() for p in (self.l["ledger"], self.l["progress"],
                                                   self.transcript, self.scratch, self.spec)}
        branches = git(self.clone, "branch", "--list", BRANCH)
        result = run_plan(self.l, False)
        self.assertEqual(result["counts"]["files_removed"], 3)
        self.assertEqual(result["counts"]["worktrees_removed"], 1)
        self.assertEqual(result["counts"]["branches_local"], 1)
        self.assertEqual(result["counts"]["branches_remote"], 1)
        for path, blob in before.items():
            self.assertEqual(open(path, "rb").read(), blob, f"dry touched {path}")
        self.assertEqual(git(self.clone, "branch", "--list", BRANCH), branches)
        self.assertTrue(os.path.isdir(self.wt) and os.path.isdir(self.clone))

    def test_apply_removes_worktree_scratch_and_merged_branch(self):
        result = run_plan(self.l, True)
        self.assertFalse(os.path.exists(self.transcript))
        self.assertFalse(os.path.exists(self.scratch))
        self.assertFalse(os.path.exists(self.spec))
        self.assertFalse(os.path.exists(self.wt))
        self.assertEqual(git(self.clone, "branch", "--list", BRANCH), "")
        self.assertEqual(git(self.bare, "for-each-ref", f"refs/heads/{BRANCH}"), "")
        self.assertTrue(os.path.isdir(self.control))       # control plane never deleted
        self.assertEqual(json.loads(open(self.l["ledger"], encoding="utf-8").read()), {})
        self.assertEqual(result["counts"]["worktrees_removed"], 1)
        self.assertEqual(result["counts"]["branches_remote"], 1)
        self.assertEqual(result["counts"]["branches_local"], 1)

    def test_shared_state_files_are_never_swept(self):
        run_plan(self.l, True)
        self.assertTrue(os.path.isfile(self.l["ledger"]))
        self.assertTrue(os.path.isfile(os.path.join(self.l["state"], "pending.json")))

    def test_alive_and_unknown_pids_keep_everything(self):
        for state in ("alive", "unknown"):
            tmp = tempfile.mkdtemp(prefix=f"fsf-gates45-{state}-")
            control = make_repo(tmp)
            clone, wt, bare = item_clone(tmp)
            l, transcript, scratch, spec = seed(tmp, control, wt)
            result = run_plan(l, True, pid_state=state)
            self.assertTrue(os.path.exists(wt) and os.path.exists(clone))
            self.assertTrue(os.path.exists(transcript) and os.path.exists(scratch))
            self.assertIn(BRANCH, git(clone, "branch", "--list", BRANCH))
            self.assertIn(BRANCH, git(bare, "for-each-ref", f"refs/heads/{BRANCH}"))
            self.assertEqual(result["counts"]["ledger_purged"], 0)
            self.assertIn(f"cleanup keep {KEY} pid alive/unknown", result["lines"])

    def test_clone_with_github_origin_is_removed(self):
        tmp = tempfile.mkdtemp(prefix="fsf-gates45-gh-")
        control = make_repo(tmp)
        clone, _wt, _bare = item_clone(tmp, origin="github")
        l, _t, _s, _p = seed(tmp, control, "", branch="")
        result = run_plan(l, True)
        self.assertFalse(os.path.isdir(clone))
        self.assertEqual(result["counts"]["clones_removed"], 1)

    def test_dirty_clone_is_kept(self):
        tmp = tempfile.mkdtemp(prefix="fsf-gates45-dirty-")
        control = make_repo(tmp)
        clone, wt, _bare = item_clone(tmp, dirty=True)
        l, _t, _s, _p = seed(tmp, control, wt)
        run_plan(l, True)
        self.assertTrue(os.path.isdir(clone))

    def test_control_plane_clone_is_never_deleted(self):
        tmp = tempfile.mkdtemp(prefix="fsf-gates45-root-")
        control = os.path.join(tmp, "software-factory")     # repo_root == local_root/<name>
        os.makedirs(control)
        git(control, "init", "-q", "-b", "main")
        git(control, "remote", "add", "origin",
            "https://github.com/aethen22org/software-factory")
        with open(os.path.join(control, "file.txt"), "wb") as fh:
            fh.write(b"control\n")
        git(control, "add", "file.txt")
        git(control, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "c")
        key = "aethen22org/software-factory#9"
        safe = "aethen22org-software-factory-9"
        l, _t, _s, _p = seed(tmp, control, "", key=key, branch="")
        with open(os.path.join(l["runs"], f"{safe}-coding-1.out"), "w", encoding="utf-8") as fh:
            fh.write("done\n")
        result = run_plan(l, True)
        self.assertIn("cleanup keep-clone software-factory control plane", result["lines"])
        self.assertTrue(os.path.isdir(control))
        self.assertEqual(result["counts"]["clones_removed"], 0)

    def test_tracked_spec_file_is_never_deleted(self):
        tmp = tempfile.mkdtemp(prefix="fsf-gates45-tracked-")
        control = make_repo(tmp)
        clone, wt, _bare = item_clone(tmp, tracked_spec=True)
        l, _t, _s, _p = seed(tmp, control, wt, spec_local=False)
        run_plan(l, True)
        self.assertTrue(os.path.isfile(os.path.join(clone, "docs", "specs", "issue-9.md")))

    def test_refused_remote_delete_blocks_and_keeps_both_refs(self):
        real_run = hygiene.run

        def refusal(args, timeout=60):
            if "push" in args:
                return False, "approval mode refuses remote writes"
            return real_run(args, timeout)

        with mock.patch.object(hygiene, "run", refusal):
            result = run_plan(self.l, True)
        self.assertEqual(result["counts"]["blocked"], 1)
        self.assertIn("cleanup blocked remote-branch", "\n".join(result["lines"]))
        self.assertIn(BRANCH, git(self.bare, "for-each-ref", f"refs/heads/{BRANCH}"))
        self.assertIn(BRANCH, git(self.clone, "branch", "--list", BRANCH))
        self.assertEqual(result["counts"]["branches_local"], 0)


if __name__ == "__main__":
    unittest.main()
