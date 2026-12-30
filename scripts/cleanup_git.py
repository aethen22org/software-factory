"""Read-only evidence and conditional Git operations for daily file hygiene (#45).

An unreadable resource is not an absent one. A blocked item stays in the ledger
so a subsequent daily run can retry, even after a partially completed cleanup.
"""
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlencode


class Keep(Exception):
    """The item isn't eligible for cleanup."""


class Blocked(Keep):
    """A check or write failed. The daily event must report a blocked outcome."""


class Quarantined(Blocked):
    """Never dispose of an existing quarantine. Only its journal can authorize recovery."""


def run(args):
    try:
        p = subprocess.run(args, capture_output=True, timeout=60)
        output = p.stdout.decode("utf-8") if isinstance(p.stdout, bytes) else p.stdout
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise Blocked(f"{args[0]} unavailable") from exc
    if p.returncode or not isinstance(output, str):
        # Never echo subprocess output (possibly remote URLs or headers) in reports.
        raise Blocked(f"{args[0]} read/write refused")
    return output.rstrip("\r\n")


def gh(args, *, pages=False):
    try:
        data = json.loads(run(["gh", *args]))
    except ValueError as exc:
        raise Blocked("unreadable GitHub JSON") from exc
    if not pages:
        if not isinstance(data, dict):
            raise Blocked("expected a GitHub object")
        return data
    if (not isinstance(data, list) or not data or not all(isinstance(page, list) for page in data)
            or not all(isinstance(row, dict) for page in data for row in page)):
        raise Blocked("unreadable GitHub pages")
    return [row for page in data for row in page]


def rows(endpoint):
    return gh(["api", "--paginate", "--slurp", endpoint], pages=True)


def labels(issue):
    values = issue.get("labels")
    if not isinstance(values, list) or not all(isinstance(row, dict) and
            isinstance(row.get("name"), str) and row["name"] for row in values):
        raise Blocked("labels unreadable")
    return {row["name"] for row in values}


def repo_open_items(repo):
    for issue in rows(f"repos/{repo}/issues?state=open&per_page=100"):
        if "pull_request" in issue or any(name.startswith("factory:") for name in labels(issue)):
            return True
    return False


def canonical(path):
    return os.path.normcase(os.path.abspath(path))


def direct(path):
    """Reject symlinks, junctions and redirected ancestors, including dangling links."""
    path = Path(path).absolute()
    if (canonical(path) != canonical(os.path.realpath(path)) or ".." in path.parts
            or any(p.is_symlink() or getattr(p, "is_junction", lambda: False)()
                   for p in (path, *path.parents))):
        raise Blocked("redirected path")
    return path


def git(root, *args):
    return run(["git", "--no-optional-locks", "--no-lazy-fetch", "--no-replace-objects",
                "-C", os.fspath(root), *args])


def verify_origin(root, repo):
    if (not direct(root).is_dir() or not direct(Path(root, ".git")).is_dir()
            or canonical(git(root, "rev-parse", "--show-toplevel")) != canonical(root)):
        raise Blocked("missing or nested clone")
    for flags in (("--all",), ("--push", "--all")):
        url = git(root, "remote", "get-url", *flags, "origin")
        if not re.fullmatch(rf"(?:https://|ssh://git@|git@)github\.com[:/]{re.escape(repo)}(?:\.git)?/?",
                            url, re.I):
            raise Blocked("origin mismatch")


def _clone_path(loc, repo):
    if not re.fullmatch(r"[\w-]+/[\w.-]+", repo) or repo.split("/")[1] in (".", ".."):
        raise Blocked("invalid item repository")
    return direct(Path(loc["local_root"], repo.split("/")[1]))


def _reservation(loc, root):
    return (direct(root.with_name(root.name + ".quarantine")),
            direct(Path(loc["state"], "clone-quarantine-" + root.name + ".json")))


def clone_root(loc, repo):
    root = _clone_path(loc, repo)
    if any(p.exists() for p in _reservation(loc, root)):
        raise Quarantined("occupied clone quarantine")
    verify_origin(root, repo)
    return root


def worktree(loc, entry, safe, root, scan):
    expected = direct(Path(loc["runs"], "wt-" + safe))
    wt = entry.get("worktree")
    if wt and canonical(direct(wt)) != canonical(expected):
        raise Blocked("unexpected worktree path")
    if not expected.exists():
        return None, None
    if not wt or not expected.is_dir() or not direct(expected / ".git").is_file():
        raise Blocked("unregistered worktree")
    # The launcher currently registers its detached worktrees with the control
    # plane. An item clone may also own one; never guess after a Git refusal.
    owner = direct(entry.get("worktree_repo") or root or loc["repo_root"])
    if (canonical(owner) not in {canonical(loc["repo_root"]), canonical(root or loc["repo_root"])}
            or any(expected == direct(loc[k]) or expected in direct(loc[k]).parents
                   for k in ("repo_root", "local_root", "runs", "state"))
            or not scan or not scan._registered_worktree(str(owner), str(expected))
            or canonical(git(expected, "rev-parse", "--show-toplevel")) != canonical(expected)
            or canonical(git(expected, "rev-parse", "--path-format=absolute", "--git-common-dir"))
            != canonical(owner / ".git")):
        raise Blocked("worktree identity mismatch")
    return owner, expected


def local_spec(wt, num):
    if not wt or not num:
        return None
    relative = f"docs/specs/issue-{num}.md"
    target = direct(wt / relative)
    if not target.exists():
        return None
    # A nonzero git exit is not proof of absence. Check both the index and HEAD
    # so a staged deletion cannot turn a tracked spec into a deletion candidate.
    if (not target.is_file() or git(wt, "ls-files", "--cached", "--", relative)
            or git(wt, "ls-tree", "--name-only", "HEAD", "--", relative)):
        raise Keep("tracked or invalid spec")
    return target


def _oid(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}", value):
        raise Blocked("invalid Git OID")
    return value


def pr_evidence(repo, branch, pr, default, scan, gate_owner="aethen22"):
    query = urlencode({"state": "all", "head": repo.split("/")[0] + ":" + branch, "per_page": 100})
    matches = rows(f"repos/{repo}/pulls?{query}")
    for row in matches:
        if row.get("state") == "open":
            raise Keep("open PR")
        if row.get("state") != "closed" or type(row.get("number")) is not int:
            raise Blocked("invalid PR listing")
    if not pr and matches:
        if len(matches) != 1:
            raise Blocked("ambiguous PR")
        pr = matches[0]["number"]
    if not pr:
        return None
    if type(pr) is not int or pr <= 0 or any(r["number"] != pr for r in matches):
        raise Blocked("PR identity mismatch")
    data = gh(["pr", "view", str(pr), "--repo", repo, "--json",
               "number,state,isCrossRepository,headRefName,headRefOid,baseRefName"])
    if (data.get("number") != pr or data.get("state") != "MERGED"
            or data.get("isCrossRepository") is not False or data.get("headRefName") != branch
            or data.get("baseRefName") != default):
        raise Keep("PR not merged into default or identity changed")
    tip = _oid(data.get("headRefOid"))
    return _reviewed_tip(repo, pr, tip, scan, gate_owner)


def _reviewed_tip(repo, pr, tip, scan, gate_owner):
    # After a branch is deleted the PR still records the merged head. Verify
    # fresh declarations against that head, without invoking tick-side writes.
    inline = rows(f"repos/{repo}/pulls/{pr}/comments")
    reviews = rows(f"repos/{repo}/pulls/{pr}/reviews")
    if not scan or any(not isinstance(r.get("body"), str) or not scan._report_time(r)
                       for r in inline + reviews):
        raise Blocked("unreadable review")
    inventory = scan.verdict_report(inline + reviews)
    roots = scan._inline_ids(inline)
    if (any(type(cid) is not int or cid <= 0 for cid in roots)
            or any(row.get("in_reply_to_id") is not None and row["in_reply_to_id"] not in roots for row in inline)):
        raise Keep("unattributed inline discussion")
    ids = set(map(str, roots)) | set(inventory["findings"])
    if not ids:
        return tip
    return _verified_verdict(scan, gate_owner, pr, tip, inventory, ids, reviews, inline)


def _verified_verdict(scan, gate_owner, pr, tip, inventory, ids, reviews, inline):
    # A reply, an earlier vote or an owner-looking marker on a foreign review
    # cannot retire a thread. Require a single later report on the merged head.
    at = inventory.get("at")
    candidates = [r for r in reviews if scan._report_time(r) == at]
    if not at or len(candidates) != 1 or any(k.startswith("unattributed-") for k in ids):
        raise Keep("unresolved review")
    row = candidates[0]
    report = scan.worker_report(row, gate_owner, pr, tip)
    if (not report or report["stage"] not in ("adversary", "review-recheck")
            or report["head"] != tip or report["verdicts"] != inventory["verdicts"]
            or any(report["verdicts"].get(k) not in ("fixed", "withdrawn") for k in ids)):
        raise Keep("unresolved review")
    for comment in inline:
        updated = scan._utc(comment.get("updated_at", comment.get("created_at")))
        if not updated or max(updated, scan._report_time(comment)) >= at:
            raise Keep("inline discussion after verdict")
    return tip


def _remote(root, ref):
    output = git(root, "ls-remote", "--symref", "origin", "HEAD", ref)
    refs = {}
    for row in output.splitlines():
        value, sep, name = row.partition("\t")
        if name == "HEAD" and value.startswith("ref: refs/heads/"):
            name, value = "default", value[len("ref: refs/heads/"):]
        if not sep or name in refs or name not in ("default", "HEAD", ref) or not value:
            raise Blocked("ambiguous remote refs")
        refs[name] = value
    if not refs.get("default"):
        raise Blocked("unknown remote default")
    return refs["default"], _oid(refs.get("HEAD")), _oid(refs[ref]) if ref in refs else None


def _has_object(root, oid):
    """Is this exact commit readable in THIS clone? A nonzero exit is not absence-proof."""
    try:
        git(root, "cat-file", "-e", _oid(oid) + "^{commit}")
    except Blocked:
        return False
    return True


@contextmanager
def ancestry_repo(root, default, base):
    """A server-side landing may be missing locally. Never fetch into a user's clone:
    even resetting the old tracking tip would change objects, reflogs and concurrent refs."""
    base = _oid(base)
    if _has_object(root, base):
        yield root
        return
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,80}", default) or ".." in default:
        raise Blocked("invalid remote default for ancestry fetch")
    url = git(root, "ls-remote", "--get-url", "origin")
    with tempfile.TemporaryDirectory(prefix="factory-ancestry-") as evidence:
        git(evidence, "init", "--bare", "-q")
        git(evidence, "fetch", "--no-tags", "--no-write-fetch-head", "-q", "--", url,
            f"refs/heads/{default}:refs/heads/evidence")
        if git(evidence, "rev-parse", "refs/heads/evidence^{commit}") != base:
            raise Blocked("remote default changed")
        yield evidence


def _local(root, ref):
    data = git(root, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", ref)
    if not data:
        return None
    fields = data.split()
    if len(fields) != 2 or fields[0] != ref:
        raise Blocked("ambiguous local ref")
    return _oid(fields[1])


def _worktrees(root):
    listing = git(root, "worktree", "list", "--porcelain", "-z")
    for block in listing.strip("\0").split("\0\0"):
        values = {line.partition(" ")[0]: line.partition(" ")[2] for line in block.split("\0")}
        if not values.get("worktree"):
            raise Blocked("unreadable worktree list")
        yield canonical(values["worktree"]), values.get("branch")


def branch_plan(root, repo, branch, entry, wt, scan, *, gate_owner="aethen22", worktree_head=None):
    ref = "refs/heads/" + branch
    git(root, "check-ref-format", ref)
    default, base, remote = _remote(root, ref)
    if branch == default:
        raise Keep("default branch")
    local = _local(root, ref)
    merged = pr_evidence(repo, branch, entry.get("pr"), default, scan, gate_owner)
    tips = {remote, local, worktree_head} - {None, merged}
    if tips:
        with ancestry_repo(root, default, base) as evidence:
            for oid in tips:
                git(evidence, "merge-base", "--is-ancestor", oid, base)
    for path, checked in _worktrees(root):
        if checked == ref and (not wt or path != canonical(wt)):
            raise Keep("branch checked out elsewhere")
    return ref, local, remote, base, default


def delete_remote(root, ref, oid, apply):
    if not oid:
        return 0
    if apply:
        try:
            git(root, "push", f"--force-with-lease={ref}:{oid}", "origin", "--delete", ref)
            if _remote(root, ref)[2] is not None:
                raise Blocked("remote ref remains")
        except Blocked as exc:
            raise Blocked("remote-branch refused or changed") from exc
    return 1


def delete_local(root, ref, oid, apply):
    if not oid:
        return 0
    if apply:
        if any(checked == ref for _, checked in _worktrees(root)):
            raise Blocked("branch in use")
        git(root, "update-ref", "--no-deref", "-d", ref, oid)
        if _local(root, ref):
            raise Blocked("local ref remains")
    return 1


def _retry_readonly(func, path, exc):
    if os.name != "nt" or not isinstance(exc[1], PermissionError) or not direct(path).is_file():
        raise exc[1]
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    func(path)


def _identity(path):
    info = direct(path).stat()
    if not info.st_ino or not stat.S_ISDIR(info.st_mode):
        raise Blocked("directory identity unavailable")
    return [info.st_dev, info.st_ino]


def _clean(root, spec=None):
    """Porcelain alone hides skip-worktree and assume-unchanged edits. Require
    normal index entries and no nested submodule checkout we cannot inspect."""
    index = git(root, "ls-files", "-v", "--stage", "-z")
    if any(not row.startswith("H ") or row.startswith("H 160000 ") for row in index.split("\0") if row):
        raise Keep("checkout index hides local work")
    status = git(root, "status", "--porcelain=v1", "-z", "--ignored", "--untracked-files=all",
                 "--ignore-submodules=none")
    if spec:
        relative = spec.relative_to(root).as_posix()
        return status in (f"?? {relative}\0", f"!! {relative}\0")
    return not status


class Checkout(NamedTuple):
    head: str
    branch: str
    directory: list
    spec: object


def checkout_state(owner, wt, num, expected_ref):
    """Bind branch/HEAD and the one owned file to the registered directory."""
    if not wt:
        return None
    identity = _identity(wt)
    if canonical(git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir")) != canonical(owner / ".git"):
        raise Keep("worktree registration changed")
    head = _oid(git(wt, "rev-parse", "HEAD"))
    branch = git(wt, "rev-parse", "--symbolic-full-name", "HEAD")
    if branch not in ("HEAD", expected_ref):
        raise Keep("different worktree branch")
    spec = local_spec(wt, num)
    if not _clean(wt, spec):
        raise Keep("uncommitted worktree files")
    return Checkout(head, branch, identity, file_identity(spec) if spec else None)


def file_identity(path):
    info = direct(path).stat()
    if not info.st_ino or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise Blocked("ambiguous file identity")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _clone_state(root, repo, evidence, base, skipped, removed_refs):
    """All checks are local, including after the last remote read and after rename."""
    verify_origin(root, repo)
    if any(path != canonical(root) and path not in skipped for path, _ in _worktrees(root)):
        raise Keep("worktrees appeared during cleanup")
    head = _oid(git(root, "rev-parse", "HEAD"))
    refs = git(root, "for-each-ref", "--format=%(refname) %(objectname)")
    tips = {head}
    for line in refs.splitlines():
        ref, _, oid = line.partition(" ")
        if ref in removed_refs or ref.startswith("refs/remotes/origin/"):
            continue
        if not ref.startswith("refs/heads/"):
            raise Keep("other local refs")
        tips.add(_oid(oid))
    for tip in tips:
        git(evidence, "merge-base", "--is-ancestor", tip, base)
    if not _clean(root):
        raise Keep("clone changed during cleanup")
    return _identity(root), _identity(root / ".git"), head, refs


def _receipt(repo, slot, clone):
    return {"repo": repo, "slot": _identity(slot), "clone": _identity(clone),
            "git": _identity(clone / ".git")}


def recover_clone(loc, repo):
    """Under scan.lock, restore an interrupted move only. Never sweep a sibling by name."""
    root = _clone_path(loc, repo)
    slot, journal = _reservation(loc, root)
    moved = direct(slot / "checkout")
    if (root.exists() or not journal.is_file() or not moved.is_dir()
            or json.loads(journal.read_text(encoding="utf-8")) != _receipt(repo, slot, moved)):
        raise Blocked("occupied or unverifiable clone quarantine")
    verify_origin(moved, repo)
    if os.path.lexists(root):
        raise Blocked("clone destination occupied")
    moved.rename(root)
    slot.rmdir()  # only when empty
    journal.unlink()


def remove_clone(loc, repo, root, base, removed, apply, default="", *, check_workers=None):
    control = direct(loc["repo_root"])
    if root == control or root in control.parents or control in root.parents:
        return 0
    if root != clone_root(loc, repo):
        raise Blocked("unexpected clone path")
    skipped = {canonical(wt) for wt, _ in removed if wt} if not apply else set()
    removed_refs = {ref for _, ref in removed} if not apply else set()
    with ancestry_repo(root, default, base) as evidence:
        def check(path):
            source = path if evidence == root else evidence
            state = _clone_state(path, repo, source, base, skipped, removed_refs)
            if check_workers:
                check_workers()
            return state

        initial = check(root)
        for _ in range(2):
            if repo_open_items(repo):
                raise Keep("open factory items")
            if check(root) != initial:
                raise Keep("clone changed during cleanup")
        if not apply:
            return 1
        _quarantine_clone(loc, repo, root, check, initial)
    return 1


def _quarantine_clone(loc, repo, root, check, initial):
    slot, journal = _reservation(loc, root)
    slot.mkdir(mode=0o700)  # exclusive reservation; a collision is NEVER ours to delete
    moved = slot / "checkout"
    with journal.open("x", encoding="utf-8") as fh:
        json.dump(_receipt(repo, slot, root), fh)
        fh.flush()
        os.fsync(fh.fileno())
    root.rename(moved)
    try:
        if check(moved) != initial or os.path.lexists(root):
            raise Keep("clone changed during quarantine")
        shutil.rmtree(moved, onerror=_retry_readonly)
        if moved.exists() or os.path.lexists(root):
            raise Blocked("clone remains")
    except (Keep, OSError):
        recover_clone(loc, repo)
        raise
    slot.rmdir()
    journal.unlink()
