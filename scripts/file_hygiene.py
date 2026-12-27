#!/usr/bin/env python3
"""File hygiene (#45 S3/S4): job-log retention and automatic cleanup of finished items.

Called from daily-review.py (the 9am job / orchestrator) only. The tick never runs it:
deletion is destructive and the monitor digest must stay byte-stable (#23 C6).

Every gate fails safe - KEEP unless the condition is positively proven:
  terminal   factory:done label, or CLOSED with merge_sha, or a ledger phase
             done/terminal/merged with merge_sha, or card_status == "Done"
  finished   every recorded pid probes dead; ALIVE or UNKNOWN keeps the item
             (probe_pid semantics from factory-scan.py, #16/#23)
  readable   an unreadable label, PR-state or open-item read keeps the item
  clone      origin matches owner/repo, porcelain empty, repo has no open factory item
  remote     a refused remote delete is reported blocked and leaves BOTH refs standing
  control plane repo_root is never deleted, and a tracked spec file is never removed.

Nothing raises: a failed step is reported and skipped. Output lines carry no timestamps and
are sorted by the caller, so the daily report diffs cleanly.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import factory_config                                 # noqa: E402
import log_enrich                                     # noqa: E402

_STATE_KEEP = {"ledger.json", "pending.json", "runtime-interim.md"}
_TERMINAL_PHASES = {"done", "terminal", "merged"}


def _scan():
    """factory-scan.py beside us, for probe_pid. Loaded lazily: the tick never imports this
    module, and a partial install must not take the daily review down."""
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "factory-scan.py")
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("factory_scan_hygiene", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:                                   # noqa: BLE001
        return None


def run(args, timeout=60):
    """Subprocess -> (ok, stdout-or-message). Never raises."""
    try:
        p = subprocess.run(args, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except Exception as e:                              # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
    if p.returncode != 0:
        return False, (p.stderr or p.stdout).strip()[:300]
    return True, (p.stdout or "").strip()


def pid_state(pid):
    """'dead' | 'alive' | 'unknown'. An unprobeable pid is 'unknown', which keeps the item."""
    scan = _scan()
    if scan is None:
        return "unknown"
    state, _reason = scan.probe_pid(pid)
    dead = getattr(scan, "PROBE_DEAD", "dead")
    alive = getattr(scan, "PROBE_ALIVE", "alive")
    return "dead" if state == dead else ("alive" if state == alive else "unknown")


def resolve(cfg=None):
    """Locations with the documented precedence: env -> config paths: -> derived. -> dict."""
    if cfg is None:
        _path, cfg = factory_config.find_config(__file__)
    cfg = cfg if isinstance(cfg, dict) else {}
    block = cfg.get("paths")
    block = block if isinstance(block, dict) else {}
    derived = factory_config.derived_repo_root(__file__)
    local_root = cfg.get("local_root") or derived
    try:
        repo = factory_config._expand(block.get("repo_root") or "", {"local_root": local_root})
    except Exception:                                   # noqa: BLE001
        repo = ""
    repo = os.environ.get("FACTORY_REPO") or repo or derived

    def child(key, tail):
        try:
            value = factory_config._expand(block.get(key) or "",
                                           {"local_root": local_root, "repo_root": repo})
        except Exception:                               # noqa: BLE001
            value = ""
        return value or os.path.join(repo, *tail)

    return {"repo_root": repo, "local_root": local_root,
            "config": os.environ.get("FACTORY_CONFIG") or block.get("config")
                      or os.path.join(repo, "config.yaml"),
            "ledger": os.environ.get("FACTORY_LEDGER") or child("ledger", ("state", "ledger.json")),
            "progress": os.environ.get("FACTORY_PROGRESS")
                        or child("progress", ("logs", "progress.jsonl")),
            "state": child("state", ("state",)),
            "runs": child("runs", ("runs",))}


def load_json(path, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def save_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def retention_days(cfg):
    try:
        days = float((cfg or {}).get("retention_days"))
    except (TypeError, ValueError):
        days = 1.0
    return days if days > 0 else 1.0


def filter_lines(progress, cutoff):
    """(kept, dropped). An unparsable or undated line is KEPT - never delete evidence you
    cannot date. Reads fresh every call so a concurrent append is not lost."""
    kept, dropped = [], 0
    try:
        lines = open(progress, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        return [], 0
    for line in lines:
        if not line.strip():
            continue
        try:
            ts = datetime.fromisoformat(str(json.loads(line).get("ts", "")))
        except (json.JSONDecodeError, ValueError, TypeError):
            kept.append(line)
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if ts >= cutoff:
            kept.append(line)
        else:
            dropped += 1
    return kept, dropped


def purge_log(progress, days, apply=True):
    """Drop events older than `days`; dry runs report without writing. The filter is re-run
    immediately before the atomic replace so an append from the tick survives. -> (kept, dropped)."""
    if not os.path.isfile(progress):
        return 0, 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    kept, dropped = filter_lines(progress, cutoff)
    if apply and dropped:
        kept, dropped = filter_lines(progress, cutoff)      # fresh read, right before replace
        try:
            tmp = progress + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write("\n".join(kept) + "\n")
            os.replace(tmp, progress)
        except OSError:
            return len(kept), 0
    return len(kept), dropped


def split_key(key):
    """'owner/repo#num' -> (repo, num); a card key -> ('', '')."""
    if "#" in key:
        repo, _, num = key.partition("#")
        return repo, num
    return "", ""


def pids(entry):
    out = []
    if isinstance(entry.get("pid"), int):
        out.append(entry["pid"])
    for key, value in entry.items():
        if key.endswith("_pid") and isinstance(value, int):
            out.append(value)
    for group in ("attempt_pids", "apids"):
        block = entry.get(group)
        if isinstance(block, dict):
            out += [v for v in block.values() if isinstance(v, int)]
    return out


def in_flight(entry):
    """True when any recorded pid is alive or unknown. Dead-only means finished."""
    return any(pid_state(p) != "dead" for p in pids(entry))


def item_terminal(repo, num, entry):
    """-> (True|False, reason). Fail-closed: an unreadable GitHub read is False (keep)."""
    if entry.get("merge_sha") and str(entry.get("phase") or "").lower() in _TERMINAL_PHASES:
        return True, "merged"
    if str(entry.get("card_status") or "").lower() == "done":
        return True, "card done"
    if repo and num:
        ok, data = run(["gh", "issue", "view", str(num), "--repo", repo,
                        "--json", "labels,state"])
        if not ok or not isinstance(data, dict):
            return False, "labels unreadable"
        names = {l.get("name") for l in (data.get("labels") or []) if isinstance(l, dict)}
        if "factory:done" in names:
            return True, "factory:done"
        if data.get("state") != "CLOSED":
            return False, "issue open"
        pr = entry.get("pr")
        if pr:
            ok, pdata = run(["gh", "pr", "view", str(pr), "--repo", repo, "--json", "state"])
            if not ok or not isinstance(pdata, dict):
                return False, "pr state unreadable"
            if pdata.get("state") != "MERGED":
                return False, "pr not merged"
        if entry.get("merge_sha"):
            return True, "closed+merge_sha"
        return False, "closed without merge proof"
    return False, "no issue to read"


def posix(path):
    return str(path).replace("\\", "/")


def scratch_files(loc, safe):
    """runs/<safe>-*.out and state/<safe>-* scratch for one item; shared state files kept."""
    found = []
    for directory in (loc["runs"], loc["state"]):
        if not os.path.isdir(directory):
            continue
        for name in sorted(os.listdir(directory)):
            if name in _STATE_KEEP or name.endswith(".tmp"):
                continue
            path = os.path.join(directory, name)
            if os.path.isfile(path) and name.startswith(safe):
                found.append(posix(path))
    return found


def local_specs(loc, wt, num):
    """Untracked docs/specs/issue-<n>.md in the item worktree. Never a tracked file."""
    root = wt if wt and os.path.isdir(wt) else loc["repo_root"]
    if not root or not os.path.isdir(root):
        return []
    target = os.path.join(root, "docs", "specs", f"issue-{num}.md")
    if not os.path.isfile(target):
        return []
    ok, _out = run(["git", "-C", root, "ls-files", "--error-unmatch",
                    f"docs/specs/issue-{num}.md"])
    return [] if ok else [posix(target)]


def default_branch(root):
    ok, ref = run(["git", "-C", root, "symbolic-ref", "refs/remotes/origin/HEAD"])
    if ok and ref.startswith("refs/remotes/"):
        return ref[len("refs/remotes/"):]
    return "origin/main"


def branch_merged(root, branch, entry):
    """True only on positive proof: a MERGED PR, or a tip that is an ancestor of the default."""
    pr = entry.get("pr")
    if pr:
        ok, data = run(["gh", "pr", "view", str(pr), "--json", "state"])
        if ok and isinstance(data, dict) and data.get("state") == "MERGED":
            return True
    ok, _ = run(["git", "-C", root, "merge-base", "--is-ancestor", branch, default_branch(root)])
    return ok


def delete_branches(root, branch, entry, counts, lines, apply):
    """Delete a proven-merged branch. Remote first: a refused remote write leaves BOTH refs."""
    if not branch or branch == default_branch(root) or branch in ("main", "master"):
        lines.append(f"cleanup keep-branch {branch} default")
        return
    if not branch_merged(root, branch, entry):
        lines.append(f"cleanup keep-branch {branch} not merged")
        return
    if not apply:
        counts["branches_local"] += 1
        counts["branches_remote"] += 1
        return
    ok, ref = run(["git", "-C", root, "ls-remote", "origin", f"refs/heads/{branch}"])
    if ok and ref.strip():
        ok, msg = run(["git", "-C", root, "push", "origin", "--delete", f"refs/heads/{branch}"])
        if not ok:
            counts["blocked"] += 1
            lines.append(f"cleanup blocked remote-branch {branch} {log_enrich.sanitize(msg, 120)}")
            return                                  # R2: never reroute a refused write
        counts["branches_remote"] += 1
    ok, msg = run(["git", "-C", root, "branch", "-D", branch])
    if ok:
        counts["branches_local"] += 1
    else:
        lines.append(f"cleanup branch-fail {branch} {log_enrich.sanitize(msg, 120)}")


def repo_open_items(repo):
    """True when the repo still has an open factory item, or the read is unreadable."""
    ok, data = run(["gh", "issue", "list", "--repo", repo, "--state", "open", "--json", "labels"])
    if not ok or not isinstance(data, list):
        return True
    return any(isinstance(l, dict) and str(l.get("name") or "").startswith("factory:")
               for d in data for l in (d.get("labels") or []))


def _rmtree(path):
    """Remove a git clone/worktree on Windows: git writes read-only object files, so clear the
    flag first. -> bool (False means it is still there)."""
    try:
        for root, dirs, files in os.walk(path):
            for name in files:
                try:
                    os.chmod(os.path.join(root, name), 0o600)
                except OSError:
                    pass
        shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass
    return not os.path.exists(path)


def remove_clone(loc, repo, counts, lines, apply):
    """Delete C:/github/<repo-name> only when nothing in that repo is still factory-live."""
    name = repo.split("/")[1] if "/" in repo else repo
    path = os.path.join(loc["local_root"], name)
    if os.path.normcase(os.path.normpath(path)) == os.path.normcase(os.path.normpath(loc["repo_root"])):
        lines.append(f"cleanup keep-clone {name} control plane")
        return
    if not os.path.isdir(path):
        return
    ok, url = run(["git", "-C", path, "remote", "get-url", "origin"])
    if not ok or not re.search(rf"github\.com[:/]{re.escape(repo)}(?:\.git)?", url or "", re.I):
        lines.append(f"cleanup keep-clone {name} origin mismatch")
        return
    ok, status = run(["git", "-C", path, "status", "--porcelain"])
    if not ok or status.strip():
        lines.append(f"cleanup keep-clone {name} dirty")
        return
    if repo_open_items(repo):
        lines.append(f"cleanup keep-clone {name} open factory items")
        return
    if apply:
        if not _rmtree(path):
            lines.append(f"cleanup clone-fail {name}")
            return
    counts["clones_removed"] += 1


def clone_root(loc, repo):
    """The clone an item's branches and worktrees live in (never the control plane unless it IS
    the item repo). -> path string."""
    name = repo.split("/")[1] if "/" in repo else ""
    if not name:
        return loc["repo_root"]
    path = os.path.join(loc["local_root"], name)
    return path if os.path.isdir(path) else loc["repo_root"]


def plan(loc, cfg, apply=False):
    """Report first, delete second. -> {"counts": {...}, "lines": [...]}."""
    counts = {"logs_purged": 0, "ledger_purged": 0, "pending_purged": 0, "files_removed": 0,
              "worktrees_removed": 0, "clones_removed": 0, "branches_local": 0,
              "branches_remote": 0, "blocked": 0, "kept": 0}
    lines = []
    days = retention_days(cfg)
    kept, dropped = purge_log(loc["progress"], days, apply)
    counts["logs_purged"] = dropped
    lines.append(f"cleanup log-retention days={days:g} kept={kept} purged={dropped}")

    led = load_json(loc["ledger"], {})
    if not isinstance(led, dict):
        led = {}
    finished = []
    for key in sorted(led):
        entry = led.get(key) or {}
        repo, num = split_key(key)
        terminal, reason = item_terminal(repo, num, entry)
        if terminal is not True:
            counts["kept"] += 1
            lines.append(f"cleanup keep {key} {reason}")
            continue
        if in_flight(entry):
            counts["kept"] += 1
            lines.append(f"cleanup keep {key} pid alive/unknown")
            continue
        safe = re.sub(r"[^A-Za-z0-9._-]", "-", key)
        wt = entry.get("worktree")
        root = clone_root(loc, repo)
        files = scratch_files(loc, safe)
        specs = local_specs(loc, wt, num)
        counts["files_removed"] += len(files) + len(specs)
        if wt and os.path.exists(wt):
            counts["worktrees_removed"] += 1
        branch = entry.get("branch") or (f"factory-{repo.split('/')[1]}-{num}" if repo and num else "")
        if apply:
            for path in files + specs:
                try:
                    os.remove(path)
                except OSError:
                    lines.append(f"cleanup file-fail {path}")
            if wt and os.path.exists(wt):
                ok, msg = run(["git", "-C", loc["repo_root"], "worktree", "remove", "--force", wt])
                if not ok and root != loc["repo_root"]:
                    ok, msg = run(["git", "-C", root, "worktree", "remove", "--force", wt])
                if not ok:
                    _rmtree(wt)
                if os.path.exists(wt):
                    counts["worktrees_removed"] -= 1
                    lines.append(f"cleanup worktree-fail {key} {log_enrich.sanitize(msg, 120)}")
        # Branch deletion comes AFTER the worktree is gone: git refuses to drop a branch that a
        # live worktree still has checked out.
        if branch:
            delete_branches(root, branch, entry, counts, lines, apply)
        finished.append(key)

    if apply and finished:
        remain = {k: v for k, v in led.items() if k not in finished}
        counts["ledger_purged"] = len(led) - len(remain)
        if counts["ledger_purged"]:
            save_atomic(loc["ledger"], remain)
        counts["pending_purged"] = prune_pending(loc["state"], finished)
    for repo in sorted({r for r, _ in (split_key(k) for k in finished)}):
        remove_clone(loc, repo, counts, lines, apply)
    return {"counts": counts, "lines": lines}


def prune_pending(state_dir, finished):
    """Drop records for items that are done. The file itself is never deleted."""
    path = os.path.join(state_dir, "pending.json")
    pending = load_json(path, {})
    if not isinstance(pending, dict):
        return 0
    removed = 0
    for field in ("work", "spawned", "capped", "worktree_cleaned", "merges", "popped"):
        rows = pending.get(field)
        if not isinstance(rows, list):
            continue
        keep = []
        for row in rows:
            key = row.get("key") if isinstance(row, dict) else row
            if key in finished:
                removed += 1
            else:
                keep.append(row)
        pending[field] = keep
    if removed:
        save_atomic(path, pending)
    return removed


def cleanup_event(counts, mode):
    """The kind=cleanup job-log line: the counts ARE the agent actions S2 asks to record."""
    return {"kind": "cleanup", "item": "", "stage": "cleanup", "status": "ok",
            "worker": "hermes",
            "note": log_enrich.sanitize(
                f"mode={mode} " + " ".join(f"{k}={v}" for k, v in sorted(counts.items())), 300),
            "actions": [f"cleanup:{k}={v}" for k, v in sorted(counts.items()) if v]}
