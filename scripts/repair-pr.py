#!/usr/bin/env python3
"""Worker-only, explicitly authorized repair of a same-repo factory PR. Never merges.

Run from the target worktree. Only continue an understood, staged resolution of a
conflict this invocation started. A failed publish is never retried with a new lease.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path


class Stop(RuntimeError):
    pass


HEADS = "refs/heads/"


def require(condition, reason):
    if not condition:
        raise Stop(reason)


def git(*args):
    p = subprocess.run(["git", *args], capture_output=True, encoding="utf-8", errors="replace",
                       env=dict(os.environ, GIT_EDITOR="true", GIT_TERMINAL_PROMPT="0"))
    # Do not echo remote URLs or authentication details on failure.
    require(not p.returncode, f"git {args[0]} failed; stop and inspect the worktree")
    return p.stdout.strip()


def verify_origin(repo):
    allowed = {f"{scheme}{repo}{suffix}".casefold()
               for scheme in ("https://github.com/", "git@github.com:", "ssh://git@github.com/")
               for suffix in ("", ".git")}
    for options in ([], ["--push"]):
        url = git("remote", "get-url", *options, "--all", "origin")
        require(url.casefold() in allowed, "unexpected or ambiguous origin")


def github_head(repo, pr, branch):
    p = subprocess.run(["gh", "pr", "view", str(pr), "--repo", repo, "--json",
                        "state,isCrossRepository,baseRefName,headRefName,headRefOid"],
                       check=True, capture_output=True)
    data = json.loads(p.stdout)
    require(data["state"] == "OPEN" and data["isCrossRepository"] is False
            and data["baseRefName"] == "main" and data["headRefName"] == branch
            and re.fullmatch("[0-9a-f]{40}", data["headRefOid"]), "unexpected PR identity")
    return data["headRefOid"]


def checkout(gitdir, branch):
    require(git("symbolic-ref", "HEAD") == HEADS + branch, "wrong branch")
    require(not git("status", "--porcelain", "--untracked-files=all"), "dirty checkout")
    for name in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                 "BISECT_LOG", "sequencer", "index.lock"):
        require(not (gitdir / name).exists(), f"operation in progress: {name}")
    return git("rev-parse", "HEAD")


def check_remote(branch, head, base):
    refs = git("ls-remote", "--symref", "origin", "HEAD", "refs/heads/main", HEADS + branch)
    lines = refs.splitlines()
    require("ref: refs/heads/main\tHEAD" in lines and f"{base}\trefs/heads/main" in lines
            and f"{head}\trefs/heads/{branch}" in lines, "remote base, head or default moved")


def linear_count(base, head):
    commits = f"{base}..{head}"
    require(not git("rev-list", "--merges", commits), "nonlinear PR history")
    return int(git("rev-list", "--count", commits))


def repair(repo, issue, pr, mode, tests):
    require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) and not repo.startswith("-")
            and issue > 0 and pr > 0, "invalid target")
    branch = f"factory-{repo.split('/')[1]}-{issue}"
    ref = HEADS + branch
    gitdir = Path(git("rev-parse", "--absolute-git-dir"))
    require(Path(git("rev-parse", "--show-toplevel")).resolve() == Path.cwd(), "run at worktree root")
    record = gitdir / "factory-repair.json"
    paused = gitdir / "rebase-merge"
    if mode != "start":
        state = json.loads(record.read_text(encoding="utf-8"))
        h, b, count = state["H"], state["B"], state["count"]
        require(state["repo"] == repo and state["pr"] == pr and state["branch"] == branch
                and (paused / "orig-head").read_text().strip() == h
                and (paused / "head-name").read_text().strip() == ref
                and (paused / "onto").read_text().strip() == b, "not this repair")
        if mode == "abort":
            git("rebase", "--abort")
            record.unlink()
            require(checkout(gitdir, branch) == h, "could not confirm original head")
            return "Aborted; report conflicts: " + ", ".join(state["paths"])
    require(tests, "supply the approved test command after --")
    verify_origin(repo)
    current = github_head(repo, pr, branch)
    if mode == "start":
        require(not record.exists(), "unfinished repair")
        h = checkout(gitdir, branch)
        require(current == h, "local head differs from GitHub")
        git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main",
            f"+{ref}:refs/remotes/origin/{branch}")
        b = git("rev-parse", "refs/remotes/origin/main")
        require(git("rev-parse", "refs/remotes/origin/" + branch) == h, "fetched head moved")
        check_remote(branch, h, b)
        count = linear_count(b, h)
        require(count and git("merge-base", h, b) != b, "no repair needed")
        state = {"repo": repo, "pr": pr, "branch": branch, "H": h, "B": b, "count": count, "tests": list(tests)}
        args = ["--no-update-refs", "--no-autostash", "--no-rebase-merges", "--no-fork-point",
                "--reapply-cherry-picks", "--empty=stop", "origin/main"]
    else:
        require(current == h, "PR moved; abort")
        require(state.get("tests") == list(tests),
                "approved test command differs from the one pinned at start")
        check_remote(branch, h, b)
        require(not git("ls-files", "-u") and not git("diff", "--name-only"), "stage resolutions first")
        changed = set(git("diff", "--cached", "--name-only", "-z").strip("\0").split("\0"))
        require(changed <= set(state["staged"]) | set(state["paths"]), "unrelated staged change")
        git("diff", "--cached", "--check")
        args = ["--continue"]
    require(git("rev-parse", "origin/main") == b, "tracking base moved; stop")
    try:
        git("rebase", *args)
    except Stop:
        if paused.is_dir():
            state["paths"] = git("diff", "--name-only", "--diff-filter=U").splitlines()
            state["staged"] = git("diff", "--cached", "--name-only").splitlines()
            record.write_text(json.dumps(state), encoding="utf-8")
            raise Stop("rebase stopped; resolve in scope and continue, otherwise abort: "
                       + ", ".join(state["paths"])) from None
        raise
    record.unlink(missing_ok=True)
    n = checkout(gitdir, branch)
    git("merge-base", "--is-ancestor", b, n)
    require(n != h and linear_count(b, n) == count, "commit count changed; do not publish")
    subprocess.run(tests, check=True)
    require(checkout(gitdir, branch) == n, "tests changed the head")
    verify_origin(repo)
    require(github_head(repo, pr, branch) == h, "PR moved during tests")
    check_remote(branch, h, b)
    git("push", f"--force-with-lease={ref}:{h}", "origin", f"HEAD:{ref}")
    require(github_head(repo, pr, branch) == n, "published head unverifiable")
    check_remote(branch, n, b)
    return f"Factory repair: H={h} B={b} N={n}\nTests passed: {json.dumps(tests)}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("start", "continue", "abort"))
    parser.add_argument("repo")
    parser.add_argument("issue", type=int)
    parser.add_argument("pr", type=int)
    parser.add_argument("tests", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.tests[:1] == ["--"]:
        args.tests.pop(0)
    try:
        print(repair(**vars(args)))
    except (Stop, OSError, KeyError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Repair stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
