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
from pathlib import Path
from urllib.parse import urlencode


class Keep(Exception):
    """The item isn't eligible for cleanup."""


class Blocked(Keep):
    """A check or write failed. The daily event must report a blocked outcome."""


def run(args):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=60,
                           encoding="utf-8", errors="strict")
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise Blocked(f"{args[0]} unavailable") from exc
    if p.returncode:
        # Never echo subprocess output (possibly remote URLs or headers) in reports.
        raise Blocked(f"{args[0]} read/write refused")
    return p.stdout.rstrip("\r\n")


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
    return run(["git", "--no-optional-locks", "-C", os.fspath(root), *args])


def verify_origin(root, repo):
    if (not direct(root).is_dir() or not direct(Path(root, ".git")).is_dir()
            or canonical(git(root, "rev-parse", "--show-toplevel")) != canonical(root)):
        raise Blocked("missing or nested clone")
    for flags in (("--all",), ("--push", "--all")):
        url = git(root, "remote", "get-url", *flags, "origin")
        if not re.fullmatch(rf"(?:https://|ssh://git@|git@)github\.com[:/]{re.escape(repo)}(?:\.git)?/?",
                            url, re.I):
            raise Blocked("origin mismatch")


def clone_root(loc, repo):
    if not re.fullmatch(r"[\w-]+/[\w.-]+", repo) or repo.split("/")[1] in (".", ".."):
        raise Blocked("invalid item repository")
    root = direct(Path(loc["local_root"], repo.split("/")[1]))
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


def pr_evidence(repo, branch, pr, default, scan):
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
    # After a branch is deleted the PR still records the merged head. Verify
    # fresh declarations against that head, without invoking tick-side writes.
    inline = rows(f"repos/{repo}/pulls/{pr}/comments")
    reviews = rows(f"repos/{repo}/pulls/{pr}/reviews")
    if not scan or any(not isinstance(r.get("body"), str) or not scan._report_time(r)
                       for r in inline + reviews):
        raise Blocked("unreadable review")
    report = scan.verdict_report(inline + reviews)
    ids = set(map(str, scan._inline_ids(inline))) | set(report["findings"])
    for finding in ids:
        vote = report["verdicts"].get(finding)
        if finding.startswith("unattributed-") or not (vote == "withdrawn" or
                (vote == "fixed" and report.get("head") == tip)):
            raise Keep("unresolved review")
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


def _remote_tracking(root):
    """Hard remote-tracking refs and their OIDs (symrefs follow, so they are left alone)."""
    out = []
    for line in git(root, "for-each-ref",
                    "--format=%(refname) %(symref) %(objectname)", "refs/remotes/").splitlines():
        fields = line.split()
        if len(fields) == 2:
            out.append((fields[0], _oid(fields[1])))
    return out


def ensure_base(root, default, base):
    """Prove ancestry against origin's EXACT default tip (#45 review-2 F22).

    ls-remote names the commit but never puts it in this clone: after a server-side rebase
    merge-base fails closed, so a merged item is kept forever. Fetching a branch head also
    refreshes origin's remote-tracking refs, so their OIDs are captured first and restored
    afterwards - the checkout ends exactly as it started, and --no-write-fetch-head leaves no
    FETCH_HEAD. Fails closed when the exact remote object still cannot be proved.
    """
    base = _oid(base)
    if _has_object(root, base):
        return base
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,80}", str(default)) or ".." in str(default):
        raise Blocked("invalid remote default for ancestry fetch")
    tracking = _remote_tracking(root)
    try:
        git(root, "fetch", "--no-write-fetch-head", "-q", "--no-tags", "origin",
            "refs/heads/" + str(default))
    except Blocked as exc:
        raise Blocked("remote default commit unavailable") from exc
    for name, oid in tracking:
        try:
            git(root, "update-ref", name, oid)
        except Blocked:
            pass                              # best-effort restore; the objects are what we need
    if not _has_object(root, base):
        raise Blocked("remote default commit unavailable")
    return base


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
        values = dict(line.partition(" ")[::2] for line in block.split("\0"))
        if not values.get("worktree"):
            raise Blocked("unreadable worktree list")
        yield canonical(values["worktree"]), values.get("branch")


def branch_plan(root, repo, branch, entry, wt, scan):
    ref = "refs/heads/" + branch
    git(root, "check-ref-format", ref)
    default, base, remote = _remote(root, ref)
    if branch == default:
        raise Keep("default branch")
    # F22: ancestry must be proved against the exact remote tip, not a name we cannot resolve.
    base = ensure_base(root, default, base)
    local = _local(root, ref)
    merged = pr_evidence(repo, branch, entry.get("pr"), default, scan)
    for oid in {remote, local} - {None, merged}:
        git(root, "merge-base", "--is-ancestor", oid, base)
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


def remove_clone(loc, repo, root, base, removed, apply, default=""):
    """A clean checkout can still contain unpushed refs, stashes or linked worktrees.

    #45 review-2 F19: the paginated GitHub lookup is slow and unheld, so a local edit made
    while it runs must never be disposed of. Every decision is re-read after the slow reads,
    immediately before disposal, and disposal is a reversible quarantine rename: the clone is
    moved aside, revalidated there, and only then deleted. Anything that changed keeps the
    clone (or puts it back) and reports a retryable outcome.
    """
    control = direct(loc["repo_root"])
    if root == control or root in control.parents or control in root.parents:
        return 0
    verify_origin(root, repo)
    skipped = {canonical(wt) for wt, _ in removed if wt} if not apply else set()
    if any(path != canonical(root) and path not in skipped for path, _ in _worktrees(root)):
        raise Keep("other registered worktrees")
    if git(root, "status", "--porcelain", "--ignored", "--untracked-files=all"):
        raise Keep("dirty clone")
    if repo_open_items(repo):
        raise Keep("open factory items")
    base = ensure_base(root, default, base) if default else _oid(base)
    # Re-read after the slow lookups: identity, worktrees, clean status, refs, ancestry.
    verify_origin(root, repo)
    # The item's own worktree is already this plan's disposal (dry keeps it on disk), so only
    # a worktree that appeared for someone else blocks the clone.
    if any(path != canonical(root) and path not in skipped for path, _ in _worktrees(root)):
        raise Keep("worktrees appeared during cleanup")
    if git(root, "status", "--porcelain", "--ignored", "--untracked-files=all"):
        raise Keep("clone changed during cleanup")
    git(root, "merge-base", "--is-ancestor", "HEAD", base)
    removed_refs = {ref for _, ref in removed} if not apply else set()
    for line in git(root, "for-each-ref", "--format=%(refname) %(objectname)").splitlines():
        ref, _, oid = line.partition(" ")
        if ref in removed_refs or ref.startswith("refs/remotes/origin/"):
            continue
        if not ref.startswith("refs/heads/"):
            raise Keep("other local refs")
        git(root, "merge-base", "--is-ancestor", _oid(oid), base)
    if repo_open_items(repo):
        raise Keep("open factory items appeared during cleanup")
    if apply:
        quarantine = direct(root.with_name(root.name + ".quarantine"))
        if quarantine.exists():
            # A previous disposal died mid-delete; finish it before touching the clone.
            shutil.rmtree(quarantine, onerror=_retry_readonly)
            if quarantine.exists():
                raise Blocked("quarantine remains")
        os.replace(root, quarantine)
        try:
            verify_origin(quarantine, repo)
            if git(quarantine, "status", "--porcelain", "--ignored", "--untracked-files=all"):
                raise Keep("clone changed during quarantine")
            shutil.rmtree(quarantine, onerror=_retry_readonly)
        except (Keep, Blocked, OSError):
            if not root.exists() and quarantine.exists():
                os.replace(quarantine, root)   # reversible: restore the clone untouched
            raise
        if quarantine.exists():
            raise Blocked("clone remains")
        if root.exists():
            raise Blocked("clone moved back unexpectedly")
    return 1
