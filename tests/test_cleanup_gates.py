"""Tests for #45 S3 cleanup gates: dry changes nothing; apply deletes only finished,
proven-merged work; anything in flight, dirty or mismatched is kept.

The item repo is a clone (C:/github/<name>) with its own bare origin, and the control plane
is a different directory, so "never delete repo_root" is a real assertion.

Run from the repo root: python -m unittest discover -s tests
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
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
CFG = {"owners": {"org": "aethen22org"}, "retention_days": 1, "cleanup_mode": "dry"}
ORIGIN = f"https://github.com/{ITEM}"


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
    wt = os.path.join(tmp, "runs", "wt-" + SAFE)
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


@contextmanager
def offline(pid_state="dead", *, labels=("factory:done",), pulls=None, issues=None,
            pr=None, reviews=None, inline=None, origin=ORIGIN, push_url=None, refuse=None):
    """Only the transport is stubbed. Real Git operations target private bare fixtures."""
    real = subprocess.run
    calls = []

    def transport(args, **kw):
        calls.append(args)
        if args[0] == "gh":
            if args[1:3] == ["issue", "view"]:
                result = {"number": int(args[3]), "state": "CLOSED", "labels": [{"name": v} for v in labels]}
            elif args[1:3] == ["pr", "view"]:
                assert args[4:6] == ["--repo", ITEM]
                result = pr
            else:
                assert args[1:4] == ["api", "--paginate", "--slurp"]
                url = args[-1]
                if "/issues?" in url:
                    result = issues if issues is not None else [[]]
                elif "/pulls?" in url:
                    result = pulls if pulls is not None else [[]]
                elif url.endswith("/reviews"):
                    result = [reviews or []]
                else:
                    assert url.endswith("/comments")
                    result = [inline or []]
            return subprocess.CompletedProcess(args, 0, json.dumps(result))
        assert args[0] == "git", args
        if refuse in args:
            return subprocess.CompletedProcess(args, 1, "", "denied")
        if "get-url" in args:
            return subprocess.CompletedProcess(args, 0, (push_url or origin) if "--push" in args else origin)
        if "fetch" in args:
            assert args[args.index("--") + 1].endswith("origin-item.git"), args
        if "ls-remote" in args or "push" in args:
            root = args[args.index("-C") + 1]
            assert real(["git", "-C", root, "remote", "get-url", "origin"], capture_output=True,
                        text=True).stdout.strip().endswith("origin-item.git")
        return real(args, **kw)

    with mock.patch.object(hygiene, "authorized", return_value=True), \
         mock.patch.object(hygiene, "pid_state", side_effect=lambda pid: "alive" if pid == 456 else pid_state), \
         mock.patch.object(subprocess, "run", transport):
        yield calls


def run_plan(l, apply, pid_state="dead", **kwargs):
    with offline(pid_state, **kwargs):
        return hygiene.plan(l, CFG, apply=apply)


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
        self.assertEqual(result["counts"]["files_removed"], 3, result)
        self.assertEqual(result["counts"]["ledger_purged"], 1)
        self.assertEqual(result["counts"]["pending_purged"], 1)
        self.assertEqual(result["counts"]["clones_removed"], 1)
        self.assertEqual(result["counts"]["worktrees_removed"], 1)
        self.assertEqual(result["counts"]["branches_local"], 1)
        self.assertEqual(result["counts"]["branches_remote"], 1)
        for path, blob in before.items():
            self.assertEqual(open(path, "rb").read(), blob, f"dry touched {path}")
        self.assertEqual(git(self.clone, "branch", "--list", BRANCH), branches)
        self.assertTrue(os.path.isdir(self.wt) and os.path.isdir(self.clone))

    def test_quality_preview_requires_terminal_item_and_dead_workers(self):
        report = Path(self.l["runs"], SAFE + "-quality-1.json")
        keep = [report.with_name(SAFE + "-quality-0.json"), report.with_suffix(".json.bak"),
                Path(self.l["state"], "toolset.json"), Path(self.control, "docs/QUALITY-GATES.md"),
                Path(self.control, "tests/fixtures/terraform/plan.json")]
        for path in [report, *keep]:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}")
        for args in ({"pid_state": "live"}, {"pid_state": "unknown"}, {"labels": ["factory:review"]}):
            self.assertNotIn(report.name, str(run_plan(self.l, False, **args)))
        result = run_plan(self.l, False)
        self.assertIn("cleanup removable runs/" + report.name, result["lines"])
        self.assertEqual(result["counts"]["files_removed"], 4)
        self.assertTrue(report.exists())
        run_plan(self.l, True)
        self.assertFalse(report.exists())
        self.assertTrue(all(path.exists() for path in keep))

    def test_apply_removes_worktree_scratch_and_merged_branch(self):
        # Another live item needs the clone, so both ref deletions can be inspected.
        led = hygiene._read(self.l["ledger"])
        led[ITEM + "#95"] = {"phase": "coding-in-flight", "pid": 456, "coding_attempt": 3}
        hygiene.factory_config.save_json(self.l["ledger"], led)
        sibling = Path(self.l["runs"], SAFE + "5-coding-1.out")
        sibling.write_text("live")
        other = Path(self.l["runs"], SAFE + "-not-a-worker.out")
        other.write_text("not scratch")
        result = run_plan(self.l, True)
        self.assertFalse(os.path.exists(self.transcript), result)
        self.assertTrue(sibling.exists() and other.exists())
        self.assertFalse(os.path.exists(self.scratch))
        self.assertFalse(os.path.exists(self.spec))
        self.assertFalse(os.path.exists(self.wt))
        self.assertEqual(git(self.clone, "branch", "--list", BRANCH), "")
        self.assertEqual(git(self.bare, "for-each-ref", f"refs/heads/{BRANCH}"), "")
        self.assertTrue(os.path.isdir(self.control))       # control plane never deleted
        self.assertEqual(hygiene._read(self.l["ledger"]), {ITEM + "#95": led[ITEM + "#95"]})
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

    def test_landing_survives_following_tick_until_daily_cleanup(self):
        scan = hygiene._scan()
        led = hygiene._read(self.l["ledger"])
        pr = {"number": 7, "state": "MERGED", "isCrossRepository": False, "headRefName": BRANCH,
              "headRefOid": git(self.clone, "rev-parse", BRANCH), "baseRefName": "main"}
        led[KEY].update(phase="await-merge", landing={"pr": 7, "head": pr["headRefOid"]},
                        repair={"H": "b" * 40}, thread_ids=["F1"])
        item = {"key": KEY, "repo": ITEM, "number": 9, "action": "resume-landing", "closed": True,
                "labels": [scan.DONE]}

        def confirmed(cfg, repo, num, entry, snapshot):
            snapshot.update(pr)
            return True, 7, True

        # Complete a previously submitted landing without issuing a merge, then
        # run a fresh idle tick against the persisted state. All GitHub IO is stubbed.
        with mock.patch.multiple(scan, pr_for_issue=confirmed, run=lambda args: (True, pr),
                merge_sha=lambda *a: pr["headRefOid"], remove_labels=lambda *a: (True, ""),
                card_done=lambda *a: ("none", ""), resolve_locations=lambda: (CFG, {}),
                repo_list=lambda cfg: ([], []), scan_projects=lambda *a: ([], []),
                closed_issue_numbers=lambda *a: {KEY: "closed"}, LEDGER=self.l["ledger"],
                STATE=self.l["state"], PROGRESS=self.l["progress"]):
            self.assertTrue(scan.merge_stage(CFG, item, led)[0])
            scan.save_ledger(led)
            scan.main()
            self.assertEqual(scan.load_ledger()[KEY]["phase"], "terminal")
            self.assertTrue(Path(self.wt).exists() and Path(self.transcript).exists())
        result = run_plan(self.l, True, pr=pr, pulls=[[{"state": "closed", "number": 7}]])
        self.assertFalse(os.path.isdir(self.clone), result)
        self.assertEqual(result["counts"]["clones_removed"], 1)
        self.assertFalse(os.path.exists(self.wt))
        self.assertEqual(hygiene._read(self.l["ledger"]), {})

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
        self.assertEqual(hygiene.resources.remove_clone(l, ITEM, Path(control), "", [], True), 0)
        self.assertTrue(os.path.isdir(control))

    def test_tracked_spec_file_is_never_deleted(self):
        self.assertEqual(run_plan(self.l, True, refuse="ls-files")["counts"]["blocked"], 1)
        self.assertTrue(os.path.isfile(self.spec))
        git(self.wt, "add", "docs/specs/issue-9.md")
        self.assertEqual(run_plan(self.l, True)["counts"]["worktrees_removed"], 0)
        self.assertTrue(os.path.isfile(self.spec))

    def advance_origin(self):
        """A second clone commits on main and pushes: origin's tip exists ONLY on the remote."""
        adv = os.path.join(self.tmp, "advancer")
        subprocess.run(["git", "clone", "-q", self.bare, "advancer"], cwd=self.tmp,
                       capture_output=True)
        with open(os.path.join(adv, "server.txt"), "wb") as fh:
            fh.write(b"server side\n")
        git(adv, "add", "server.txt")
        git(adv, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "advanced")
        git(adv, "push", "-q", "origin", "main:main")
        return git(adv, "rev-parse", "HEAD")

    def metadata(self):
        root = Path(self.clone, ".git")
        return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def test_preview_never_creates_an_absent_tracking_ref(self):
        self.advance_origin()
        git(self.clone, "update-ref", "-d", "refs/remotes/origin/main")
        before = self.metadata()
        result = run_plan(self.l, False)
        self.assertEqual(result["counts"]["clones_removed"], 1, result)
        self.assertEqual(before, self.metadata())

    def test_remote_only_default_tip_is_proved_without_mutating_the_checkout(self):
        """F22: ls-remote names origin's tip but never puts that commit in the item clone, so
        ancestry used to fail closed. Only a disposable bare repo receives remote objects."""
        tip = self.advance_origin()
        probe = subprocess.run(["git", "-C", self.clone, "cat-file", "-e", tip + "^{commit}"],
                               capture_output=True)
        self.assertNotEqual(probe.returncode, 0)      # the exact remote object is unreadable
        refs_before = git(self.clone, "for-each-ref", "--format=%(refname) %(objectname)")
        before = self.metadata()
        dry = run_plan(self.l, False)
        self.assertEqual(before, self.metadata())  # includes reflogs, objects and FETCH_HEAD
        self.assertEqual(dry["counts"]["clones_removed"], 1, dry["lines"])   # ancestry proved
        self.assertEqual(dry["counts"]["blocked"], 0, dry["lines"])
        self.assertEqual(git(self.clone, "for-each-ref", "--format=%(refname) %(objectname)"),
                         refs_before)
        self.assertFalse(Path(self.clone, "FETCH_HEAD").exists())
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), git(self.clone, "rev-parse", "main"))
        self.assertTrue(os.path.isdir(self.clone))    # dry never removes
        result = run_plan(self.l, True)
        self.assertEqual(result["counts"]["clones_removed"], 1, result["lines"])
        self.assertEqual(result["counts"]["blocked"], 0, result["lines"])
        self.assertFalse(os.path.isdir(self.clone))
        self.assertFalse(Path(self.clone, "FETCH_HEAD").exists())
        self.assertTrue(os.path.isdir(self.control))

    def test_interleaved_local_edit_during_the_slow_lookup_keeps_the_clone(self):
        """F19: the paginated open-item lookup is slow and unheld. Anything written while it
        runs must be re-read before disposal, and the clone must survive with a retry record."""
        def lookup(*_args):
            with open(os.path.join(self.clone, "new-note.txt"), "wb") as fh:
                fh.write(b"someone edited the clone mid-lookup\n")
            return False

        with offline(), mock.patch.object(hygiene.resources, "repo_open_items", lookup):
            result = hygiene.plan(self.l, CFG, apply=True)
        self.assertTrue(os.path.isdir(self.clone), result["lines"])
        self.assertTrue(os.path.isfile(os.path.join(self.clone, "new-note.txt")))
        self.assertEqual(result["counts"]["clones_removed"], 0)
        self.assertIn(f"cleanup keep {ITEM} clone changed during cleanup", result["lines"])
        self.assertFalse(Path(self.clone + ".quarantine").exists())
        # The blocked item stays in the ledger so the next daily run can retry.
        self.assertIn(KEY, hygiene._read(self.l["ledger"]))
        self.assertEqual(result["counts"]["ledger_purged"], 0)

    def test_worktree_appearing_for_someone_else_keeps_the_clone(self):
        """F19: only the worktrees THIS plan is disposing may be ignored during the recheck."""
        def add_worktree(*_args):
            git(self.clone, "worktree", "add", "--detach",
                os.path.join(self.tmp, "someone-else"), "HEAD")
            return False

        with offline(), mock.patch.object(hygiene.resources, "repo_open_items", add_worktree):
            result = hygiene.plan(self.l, CFG, apply=True)
        self.assertTrue(os.path.isdir(self.clone), result["lines"])
        self.assertIn(f"cleanup keep {ITEM} worktrees appeared during cleanup", result["lines"])
        self.assertEqual(result["counts"]["clones_removed"], 0)

    def test_final_open_items_read_cannot_hide_a_clean_unpushed_commit(self):
        calls = []

        def lookup(repo):
            calls.append(repo)
            if len(calls) == 2:
                git(self.clone, "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "commit", "-q", "--allow-empty", "-m", "private work")
            return False

        with offline(), mock.patch.object(hygiene.resources, "repo_open_items", lookup):
            result = hygiene.plan(self.l, CFG, apply=True)
        self.assertEqual(calls, [ITEM, ITEM])
        self.assertEqual(result["counts"]["clones_removed"], 0, result)
        self.assertEqual(git(self.clone, "rev-list", "--count", "origin/main..HEAD"), "1")
        self.assertIn(KEY, hygiene._read(self.l["ledger"]))

    def test_new_ref_in_quarantine_restores_clone(self):
        check = hygiene.resources._clone_state

        def interleave(path, *args):
            if path.name == "checkout":
                git(path, "branch", "new-local-ref", "HEAD")
            return check(path, *args)

        with offline(), mock.patch.object(hygiene.resources, "_clone_state", interleave):
            result = hygiene.plan(self.l, CFG, apply=True)
        self.assertEqual(result["counts"]["clones_removed"], 0, result)
        self.assertIn("new-local-ref", git(self.clone, "branch", "--list"))
        self.assertIn(KEY, hygiene._read(self.l["ledger"]))

    def test_existing_quarantine_is_never_owned_by_name(self):
        slot = Path(self.clone + ".quarantine")
        slot.mkdir()
        note = slot / "unrelated.txt"
        note.write_bytes(b"not ours")
        for apply in (False, True):
            result = run_plan(self.l, apply)
            self.assertEqual(result["counts"]["blocked"], 1, result)
            self.assertEqual(result["counts"]["ledger_purged"], 0)
            self.assertTrue(Path(self.clone).exists() and Path(self.wt).exists())
            self.assertEqual(note.read_bytes(), b"not ours")

    def test_interrupted_move_recovers_only_the_recorded_clone(self):
        with offline(), mock.patch.object(hygiene.resources.shutil, "rmtree", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                hygiene.plan(self.l, CFG, apply=True)
        moved = Path(self.clone + ".quarantine", "checkout")
        self.assertTrue(moved.is_dir())
        (moved / "local.txt").write_bytes(b"after move")
        run_plan(self.l, False)
        self.assertTrue(moved.is_dir())
        result = run_plan(self.l, True)
        self.assertEqual(result["counts"]["clones_removed"], 0)
        self.assertEqual(Path(self.clone, "local.txt").read_bytes(), b"after move")
        self.assertIn(KEY, hygiene._read(self.l["ledger"]))
        self.assertFalse(moved.parent.exists())

    def test_quarantine_is_reversible_when_the_delete_fails(self):
        """F19: disposal renames the clone aside, revalidates it there, and puts it back if the
        delete cannot finish. A failed delete must never lose the checkout."""
        def locked(*_args, **_kwargs):
            raise OSError("locked")

        blob = open(Path(self.clone, "file.txt"), "rb").read()
        with offline(), mock.patch.object(hygiene.resources.shutil, "rmtree", locked):
            result = hygiene.plan(self.l, CFG, apply=True)
        self.assertTrue(os.path.isdir(self.clone), result["lines"])
        self.assertEqual(open(Path(self.clone, "file.txt"), "rb").read(), blob)
        self.assertFalse(Path(self.clone + ".quarantine").exists())
        self.assertIn(KEY, hygiene._read(self.l["ledger"]))

    def test_pipeline_comment_files_are_owned_scratch(self):
        """F25: every state file _post_comment writes is owned scratch, so a purged ledger key
        cannot leave its evidence behind. Sibling and unrelated names stay untouched."""
        scan = hygiene._scan()
        stray = Path(self.l["state"], SAFE + "-notes.md")
        stray.write_text("not pipeline-owned\n")
        other = Path(self.l["state"], "merge-evidence.md")          # no item prefix
        other.write_text("not this item\n")
        with mock.patch.object(scan, "STATE", self.l["state"]), \
             mock.patch.object(scan, "run", lambda args, timeout=60: (True, "")):
            produced = []
            for suffix in hygiene.factory_config.COMMENT_SUFFIXES:
                scan._post_comment(ITEM, 9, "evidence body", suffix=suffix)
                produced.append(Path(self.l["state"], f"{SAFE}-{suffix}.md"))
            self.assertTrue(all(p.is_file() for p in produced), produced)
            with self.assertRaises(ValueError):
                scan._post_comment(ITEM, 9, "body", suffix="not-owned")
        matched = {Path(p).name for p in hygiene.scratch_files(self.l, SAFE)}
        self.assertEqual({p.name for p in produced} - matched, set(), matched)
        self.assertNotIn(stray.name, matched)
        self.assertNotIn(other.name, matched)
        result = run_plan(self.l, True)
        self.assertTrue(all(not p.exists() for p in produced), result["lines"])
        self.assertTrue(stray.is_file() and other.is_file())

    def test_refused_remote_delete_blocks_and_keeps_both_refs(self):
        daily = _load("daily45", os.path.join(ROOT, "scripts", "daily-review.py"))
        with offline(refuse="push") as calls, mock.patch.multiple(daily, file_hygiene=hygiene,
                resolve_progress=lambda: self.l["progress"], watched_repos=lambda cfg: ([], []),
                drift_audit=lambda: {"lines": [], "failed": "", "files": []}), \
                mock.patch.object(hygiene, "resolve", return_value=self.l), \
                mock.patch.object(daily.factory_config, "find_config", return_value=("", CFG)), \
                mock.patch.object(sys, "argv", ["daily-review.py", "--cleanup", "apply"]):
            daily.main()
        events = [json.loads(row) for row in Path(self.l["progress"]).read_text().splitlines()]
        self.assertEqual([(r["kind"], r["status"]) for r in events[1:]], [("cleanup", "blocked")])
        self.assertIn("blocked=1", events[-1]["note"])
        self.assertIn("branches_local=0", events[-1]["note"])
        self.assertIn(KEY, hygiene._read(self.l["ledger"]))
        self.assertTrue(os.path.isdir(self.wt) and os.path.isfile(self.transcript))
        pushes = [args for args in calls if "push" in args]
        self.assertEqual(len(pushes), 1)
        self.assertIn(f"--force-with-lease=refs/heads/{BRANCH}:{git(self.clone, 'rev-parse', BRANCH)}", pushes[0])
        self.assertIn(BRANCH, git(self.bare, "for-each-ref", f"refs/heads/{BRANCH}"))
        self.assertIn(BRANCH, git(self.clone, "branch", "--list", BRANCH))
        self.assertTrue(os.path.isdir(self.clone))


if __name__ == "__main__":
    unittest.main()
