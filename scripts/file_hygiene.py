#!/usr/bin/env python3
"""Daily-only retention and cleanup. An unproved or failed operation keeps its inventory."""
import importlib.util
import json
import os
import re
import sys
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import cleanup_git as resources                        # noqa: E402
import factory_config                                  # noqa: E402
from cleanup_git import Blocked, Keep, direct  # noqa: E402


@lru_cache(maxsize=1)
def _scan():
    path = Path(__file__).with_name("factory-scan.py")
    try:
        spec = importlib.util.spec_from_file_location("factory_scan_hygiene", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except (ImportError, OSError):
        return None


def resolve(cfg=None):
    """Use the scan's exact paths, including its state directory and lock."""
    if cfg is None:
        _, cfg = factory_config.find_config(__file__)
    scan = _scan()
    if not scan:
        raise Blocked("scan module missing")
    return scan._resolve_paths(cfg)


def authorized(loc):
    """A stage worker is never a cleanup principal, even with inherited flags."""
    if os.environ.get("FACTORY_STAGE_WORKER"):
        return False
    runs = Path(loc["runs"]).resolve()
    for path in (Path(__file__).resolve(), Path.cwd().resolve()):
        if path == runs or runs in path.parents or any(
                p.name.lower().startswith("wt-") and p.parent.name.lower() == "runs"
                for p in (path, *path.parents)):
            return False
    return any(os.environ.get(key) == "1" for key in ("FACTORY_ORCHESTRATOR", "FACTORY_DAILY"))


def retention_days(cfg):
    try:
        days = float((cfg or {}).get("retention_days"))
    except (TypeError, ValueError):
        return 1.0
    return days if days > 0 else 1.0


def filter_lines(progress, cutoff):
    """Keep undatable evidence. Never turn a failed read into an empty replacement."""
    kept, dropped = [], 0
    with open(progress, encoding="utf-8") as fh:
        for line in fh:
            try:
                ts = factory_config.progress_time(json.loads(line))
            except ValueError:
                ts = None
            if ts is None or ts >= cutoff:
                kept.append(line)
            else:
                dropped += 1
    return kept, dropped


def purge_log(progress, days, apply=False):
    progress = direct(progress)
    if not progress.exists():
        return 0, 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    kept, dropped = filter_lines(progress, cutoff)
    if apply and dropped:
        with factory_config.file_lock(str(progress) + ".lock", wait=True):
            kept, dropped = filter_lines(progress, cutoff)
            if dropped:
                with factory_config.atomic_writer(progress) as fh:
                    fh.writelines(kept)
    return len(kept), dropped


def split_key(key):
    match = re.fullmatch(r"([\w-]+/[\w.-]+)#([1-9]\d*)", key)
    if match:
        return match.groups()
    if re.fullmatch(r"project:[\w-]+/\d+/card/[\w-]+", key):
        return "", ""
    raise Keep("unknown item key")


def pid_state(pid):
    scan = _scan()
    if not scan or type(pid) is not int or pid <= 0:
        return "unknown"
    return "dead" if scan.probe_pid(pid)[0] == scan.PROBE_DEAD else "live or unknown"


def pids(entry):
    out = [v for k, v in entry.items() if k == "pid" or k.endswith("_pid")]
    for group in ("attempt_pids", "apids", "windows_pids", "pids"):
        values = entry.get(group, [])
        if isinstance(values, dict):
            values = list(values.values())
        out.extend(values if isinstance(values, list) else [None])
    return out


def in_flight(entry, *, require_pid=True):
    found = pids(entry)
    return (require_pid and not found) or any(type(p) is not int or p <= 0 or pid_state(p) != "dead"
                                            for p in found)


def item_terminal(repo, num, entry):
    """Return fresh Done evidence separately from ledger-only eligibility."""
    data = resources.gh(["issue", "view", num, "--repo", repo, "--json", "number,state,labels"])
    labels = {label.casefold() for label in resources.labels(data)}
    if (data.get("number") != int(num) or data.get("state") != "CLOSED"
            or any(label.startswith("factory:") and label != "factory:done" for label in labels)):
        raise Keep("issue active or locked")
    if "factory:done" in labels:
        return True
    if entry.get("phase") != "terminal" or not re.fullmatch("[0-9a-f]{40}", entry.get("merge_sha") or ""):
        raise Keep("terminal proof missing")
    return False


def card_terminal(key, cfg):
    org, project, _, cid = key[len("project:"):].split("/")
    scan = _scan()
    if not scan or org != (cfg.get("owners") or {}).get("org"):
        raise Keep("unknown project")
    ok, result = scan.graphql('{ node(id: "%s") { ... on ProjectV2Item { id isArchived '
                              'project { number owner { ... on Organization { login } } } '
                              'status: fieldValueByName(name: "Status") { '
                              '... on ProjectV2ItemFieldSingleSelectValue { name } } } } }' % cid)
    if not ok or not isinstance(result, dict) or result.get("errors"):
        raise Blocked("card unreadable")
    data = result.get("data")
    node = data.get("node") if isinstance(data, dict) else None
    board = node.get("project") if isinstance(node, dict) else None
    if (not isinstance(board, dict) or not isinstance(board.get("owner"), dict)
            or not isinstance(node.get("status"), dict)):
        raise Blocked("card status unreadable")
    if (node.get("id") != cid or node.get("isArchived") is not False or board.get("number") != int(project)
            or board["owner"].get("login") != org or node["status"].get("name") != "Done"):
        raise Keep("card not done")


def _safe(key):
    return re.sub(r"[^A-Za-z0-9._-]", "-", key)


def scratch_files(loc, safe):
    """Match complete names; a prefix, a suffix or a bare issue number isn't ownership."""
    stage = r"(?:triage|spec|coding|review|review-recheck|adversary)"
    comments = "|".join(map(re.escape, factory_config.COMMENT_SUFFIXES))
    shapes = {"runs": rf"(?:{stage}-[1-9]\d*\.out|quality-[1-9]\d*\.json)",
              "state": rf"(?:{stage}-[1-9]\d*\.(?:stamp|md|pid|prompt)|(?:{comments})\.md)"}
    for directory, shape in shapes.items():
        folder = direct(loc[directory])
        if not folder.exists():
            continue
        for path in folder.iterdir():
            if not re.fullmatch(re.escape(safe) + "-" + shape, path.name) or not direct(path).is_file():
                continue
            yield path


def _scratch_stamp(path):
    identity = resources.file_identity(path)
    pid = None
    if path.suffix == ".pid":
        raw = path.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[1-9]\d{0,9}", raw):
            raise Keep("scratch pid unreadable")
        pid = int(raw)
        if pid_state(pid) != "dead" or resources.file_identity(path) != identity:
            raise Keep("scratch pid live, unknown or changed")
    return identity, pid


def _scratch(loc, key):
    return {path: _scratch_stamp(path) for path in sorted(scratch_files(loc, _safe(key)))}


def _read(path):
    try:
        with direct(path).open(encoding="utf-8") as fh:
            obj = json.load(fh)
    except FileNotFoundError:
        return {}
    if not isinstance(obj, dict):
        raise Blocked("bad state file")
    return obj


def _pending_key(row):
    if isinstance(row, str):
        return row
    if not isinstance(row, dict) or not isinstance(row.get("key"), str):
        raise Blocked("invalid pending record")
    return row["key"]


def _pending_rows(pending):
    for field in ("work", "spawned", "capped", "worktree_cleaned", "merges", "popped"):
        rows = pending.get(field, [])
        if not isinstance(rows, list):
            raise Blocked("pending records unreadable")
        for row in rows:
            yield field, _pending_key(row), row


def _pending(pending, key):
    for field, other, row in _pending_rows(pending):
        if other != key:
            continue
        if isinstance(row, dict) and ("handoff" in row or row.get("lock") or row.get("landing")
                                      or row.get("thread_ids") or row.get("unresolved")
                                      or in_flight(row, require_pid=False)):
            raise Keep("outstanding handoff or pending pid")
        yield field, row


def prune_pending(pending, finished):
    """Return a new document and projected count, shared by preview and commit."""
    result = dict(pending)
    removed = 0
    for key in finished:
        for field in {field for field, _ in _pending(pending, key)}:
            rows = result[field]
            result[field] = [row for row in rows if _pending_key(row) != key]
            removed += len(rows) - len(result[field])
    return result, removed


def eligible(key, entry, led, pending):
    if in_flight(entry):
        raise Keep("pid alive/unknown")
    if (entry.get("phase") in ("blocked", "escalated", "await-merge") or
            (not key.startswith("project:") and str(entry.get("phase")).endswith("-in-flight")) or
            any(entry.get(k) for k in ("landing", "lock", "thread_ids", "unresolved", "head_rewrite",
                                      "duplicate_pid", "duplicate_count", "repair", "handoff"))):
        raise Keep("outstanding work")
    if entry.get("run_out") and entry.get("collected_out") != entry["run_out"]:
        raise Keep("uncollected run")
    list(_pending(pending, key))
    for other in led:
        if other != key and _safe(other).casefold() == _safe(key).casefold():
            raise Keep("ambiguous scratch key")


def _peers(led, pending, key, repo):
    peers = [(k, e) for k, e in led.items() if k != key]
    for field, other, row in _pending_rows(pending):
        if other == key:
            continue
        if isinstance(row, str):
            row = {"key": other}
        # A pending-only handoff does not appear in the ledger's shared-clone
        # check. Preserve inventory until the two sources agree.
        if (repo and other not in led and (field in ("work", "spawned") or "handoff" in row or pids(row))
                and (other.casefold().startswith(repo.casefold() + "#")
                     or str(row.get("repo")).casefold() == repo.casefold())):
            raise Keep("pending item still needs clone")
        peers.append((other, row))
    return peers


def _check_peer_identity(key, repo, branch, other, peer):
    if _safe(other).casefold() == _safe(key).casefold():
        raise Keep("ambiguous scratch key")
    if branch and peer.get("branch") == branch and other.casefold().startswith(repo.casefold() + "#"):
        raise Keep("branch ownership ambiguous")


def _check_peer_paths(loc, peer, root, wt, files):
    for field in ("run_out", "collected_out", "worktree"):
        if not peer.get(field):
            continue
        path = direct(peer[field])
        if (path in files or (wt and (path == wt or wt in path.parents)) or
                (root and root != direct(loc["repo_root"]) and (path == root or root in path.parents))):
            raise Keep("resource referenced by another item")


def _terminal_target(loc, cfg, key, entry):
    repo, num = split_key(key)
    root = None
    branch = None
    done = True
    if repo:
        owners = (cfg.get("owners") or {}).values()
        if repo.split("/")[0].casefold() not in {str(o).casefold() for o in owners}:
            raise Keep("unwatched owner")
        done = item_terminal(repo, num, entry)
        root = resources.clone_root(loc, repo)
        branch = f"factory-{repo.split('/')[1]}-{num}"
        if (entry.get("branch") or branch) != branch:
            raise Keep("branch ownership ambiguous")
    else:
        card_terminal(key, cfg)
    return repo, num, root, branch, done


def _validate_checkout(owner, root, wt, num, branch):
    ref = "refs/heads/" + branch if branch and owner == root else None
    checkout = resources.checkout_state(owner, wt, num, ref)
    if checkout and owner != root:
        # Launcher worktrees registered in the control plane are detached from
        # its default, not the item's PR. Never use the item tip to prove them.
        resources.git(owner, "merge-base", "--is-ancestor", checkout.head, "refs/remotes/origin/HEAD")
    return checkout


def _prepare(loc, cfg, key, led, pending):
    entry = led[key]
    eligible(key, entry, led, pending)
    repo, num, root, branch, done = _terminal_target(loc, cfg, key, entry)
    owner, wt = resources.worktree(loc, entry, _safe(key), root, _scan())
    files = _scratch(loc, key)
    if not done and (wt or files or root != direct(loc["repo_root"])):
        raise Keep("Done required for disposal")
    for other, peer in _peers(led, pending, key, repo):
        _check_peer_identity(key, repo, branch, other, peer)
        _check_peer_paths(loc, peer, root, wt, files)
    checkout = _validate_checkout(owner, root, wt, num, branch)
    refs = None
    if repo:
        refs = resources.branch_plan(root, repo, branch, entry, wt, _scan(),
                                     gate_owner=factory_config.worker_login(cfg),
                                     worktree_head=checkout.head if checkout and owner == root else None)
        if not done and (refs[1] or refs[2]):
            raise Keep("Done required for branch disposal")
    return repo, root, owner, wt, checkout, files, refs


def _check_activity(loc, key, entry, pending, files):
    list(_pending(pending, key))
    if in_flight(entry) or _scratch(loc, key) != files:
        raise Keep("pid or scratch changed during cleanup")


def _check_checkout(candidate, loc, key, entry, pending):
    # scan.lock coordinates factory writers, not editors or external workers.
    _, root, owner, wt, checkout, files, refs = candidate
    if wt:
        expected = refs[0] if refs and owner == root else None
        if resources.checkout_state(owner, wt, split_key(key)[1], expected) != checkout:
            raise Keep("worktree changed during cleanup")
    _check_activity(loc, key, entry, pending, files)


def _remove_scratch(files, counts, apply):
    for path in sorted(files, key=lambda p: p.suffix == ".pid"):
        if apply:
            if _scratch_stamp(path) != files[path]:
                raise Keep("scratch changed before unlink")
            direct(path).unlink()
        counts["files_removed"] += 1


def _remove_worktree(owner, wt, checkout):
    flags = ["--force"] if checkout.spec else []
    resources.git(owner, "worktree", "remove", *flags, str(wt))
    if wt.exists():
        raise Blocked("worktree remains")


def _execute(candidate, counts, apply, loc, key, entry, pending):
    repo, root, owner, wt, checkout, files, refs = candidate

    if apply and refs:
        resources.verify_origin(root, repo)
    _check_checkout(candidate, loc, key, entry, pending)
    if refs:
        ref, local, remote, _, _ = refs
        counts["branches_remote"] += resources.delete_remote(root, ref, remote, apply)
    if wt:
        if apply:
            _check_checkout(candidate, loc, key, entry, pending)
            _remove_worktree(owner, wt, checkout)
        counts["worktrees_removed"] += 1
        counts["files_removed"] += int(checkout.spec is not None)
    if refs:
        if apply:
            _check_activity(loc, key, entry, pending, files)
        counts["branches_local"] += resources.delete_local(root, ref, local, apply)
    if apply:
        _check_activity(loc, key, entry, pending, files)
    _remove_scratch(files, counts, apply)


class _Cleanup:
    """One ledger snapshot shared by the preview, locked recheck and disposal."""

    def __init__(self, loc, cfg, apply):
        self.loc, self.cfg, self.apply = loc, cfg, apply
        self.counts = dict.fromkeys(("logs_purged", "ledger_purged", "pending_purged", "files_removed",
                                     "worktrees_removed", "clones_removed", "branches_local",
                                     "branches_remote", "blocked", "kept"), 0)
        self.lines = []
        self.prepared = {}

    def failed(self, key, exc):
        blocked = not isinstance(exc, Keep) or isinstance(exc, Blocked)
        self.counts["blocked" if blocked else "kept"] += 1
        reason = str(exc) if isinstance(exc, Keep) else type(exc).__name__
        self.lines.append(f"cleanup {'blocked' if blocked else 'keep'} {key} {reason}")

    def check_snapshot(self, reason):
        if self.led != _read(self.loc["ledger"]) or self.pending != _read(self.pending_path):
            raise Blocked(reason)

    def lock(self):
        return factory_config.file_lock(Path(self.loc["state"], "scan.lock")) if self.apply else nullcontext()

    def prepare(self):
        self.pending_path = Path(self.loc["state"], "pending.json")
        self.led, self.pending = _read(self.loc["ledger"]), _read(self.pending_path)
        if not all(isinstance(e, dict) for e in self.led.values()):
            raise Blocked("invalid ledger")
        for key in sorted(self.led):
            try:
                self.prepared[key] = _prepare(self.loc, self.cfg, key, self.led, self.pending)
            except resources.Quarantined as exc:
                # A recovery pass can only restore. Never adopt an occupied slot for deletion.
                if self.apply:
                    with self.lock():
                        self.check_snapshot("scan state changed during recovery")
                        eligible(key, self.led[key], self.led, self.pending)
                        resources.recover_clone(self.loc, split_key(key)[0])
                        self.lines.append(f"cleanup restored {key} interrupted quarantine; retry next run")
                self.failed(key, exc)
            except (Keep, OSError, TypeError, ValueError) as exc:
                self.failed(key, exc)

    def dispose_items(self):
        finished = set()
        for key, candidate in self.prepared.items():
            try:
                # Re-probe pids, labels, pending work, paths, PR and OIDs under the lock.
                if self.apply and candidate != _prepare(self.loc, self.cfg, key, self.led, self.pending):
                    raise Blocked("item evidence changed")
                _execute(candidate, self.counts, self.apply, self.loc, key, self.led[key], self.pending)
                if not self.apply:
                    self.lines.extend(f"cleanup removable runs/{p.name}" for p in candidate[5]
                                      if p.suffix == ".json")
                finished.add(key)
            except (Keep, OSError, TypeError, ValueError) as exc:
                self.failed(key, exc)
        return finished

    def remove_clone(self, repo, keys):
        _, root, _, _, _, _, refs = self.prepared[min(keys)]
        removed = [(self.prepared[k][3], self.prepared[k][6][0]) for k in keys]

        def check_workers():
            # Remote reads and quarantine can take minutes. No scratch may reappear.
            for key in keys:
                files = self.prepared[key][5]
                _check_activity(self.loc, key, self.led[key], self.pending, {} if self.apply else files)
                if self.apply and any(pid and pid_state(pid) != "dead" for _, pid in files.values()):
                    raise Keep("scratch pid reused")

        self.counts["clones_removed"] += resources.remove_clone(
            self.loc, repo, root, refs[3], removed, self.apply, refs[4], check_workers=check_workers)

    def finish(self, finished):
        for repo in sorted({self.prepared[k][0] for k in finished} - {""}):
            keys = {k for k in self.led if k.casefold().startswith(repo.casefold() + "#")}
            if not keys.issubset(finished):
                self.lines.append(f"cleanup keep-clone {repo} other ledger items")
                continue
            try:
                self.remove_clone(repo, keys)
            except (Keep, OSError, TypeError, ValueError) as exc:
                finished.difference_update(keys)
                self.failed(repo, exc)
        updated, removed = prune_pending(self.pending, finished)
        if self.apply and removed:
            factory_config.save_json(self.pending_path, updated)
        self.counts["pending_purged"] = removed
        if self.apply and finished:
            factory_config.save_json(self.loc["ledger"], {k: v for k, v in self.led.items() if k not in finished})
        self.counts["ledger_purged"] = len(finished)


def plan(loc, cfg, apply=False):
    """Prepare without holding up the tick. Revalidate under its lock before writes."""
    cleanup = _Cleanup(loc, cfg, apply)
    if apply and not authorized(loc):
        cleanup.failed("apply", Blocked("daily/orchestrator authority required"))
    else:
        try:
            days = retention_days(cfg)
            kept, dropped = purge_log(loc["progress"], days, apply)
            cleanup.counts["logs_purged"] = dropped
            cleanup.lines.append(f"cleanup log-retention days={days:g} kept={kept} purged={dropped}")
            cleanup.prepare()
            if cleanup.prepared:
                with cleanup.lock():
                    if apply:
                        cleanup.check_snapshot("scan state changed; retry next run")
                    cleanup.finish(cleanup.dispose_items())
        except (Keep, OSError, TypeError, ValueError, OverflowError) as exc:
            cleanup.failed("state", exc)
    return {"counts": cleanup.counts, "lines": cleanup.lines}


def cleanup_event(counts, mode):
    return {"kind": "cleanup", "item": "", "stage": "cleanup", "worker": "hermes",
            "status": "blocked" if counts.get("blocked") else "ok",
            "note": f"mode={mode} " + " ".join(f"{k}={v}" for k, v in sorted(counts.items())),
            "actions": [f"cleanup:{k}={v}" for k, v in sorted(counts.items()) if v]}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Preview reviewed, terminal-item cleanup only.")
    parser.add_argument("--cleanup", choices=["dry"], required=True)
    parser.parse_args()
    _, config = factory_config.find_config(__file__)
    preview = plan(resolve(config), config)
    print(*preview["lines"], sep="\n")
    sys.exit(int(bool(preview["counts"]["blocked"])))
