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
from cleanup_git import Blocked, Keep, canonical, direct  # noqa: E402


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
                ts = datetime.fromisoformat(str(json.loads(line).get("ts", "")))
            except (AttributeError, ValueError, TypeError):
                kept.append(line)
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts >= cutoff:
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
    data = resources.gh(["issue", "view", num, "--repo", repo, "--json", "number,state,labels"])
    labels = resources.labels(data)
    if (data.get("number") != int(num) or data.get("state") != "CLOSED"
            or any(label.startswith("factory:working-") for label in labels)
            or labels.intersection({"factory:blocked", "factory:escalated", "factory:review",
                                    "factory:ready-to-merge"})):
        raise Keep("issue active or locked")
    if "factory:done" not in labels and not (entry.get("phase") == "terminal" and
                                             re.fullmatch("[0-9a-f]{40}", entry.get("merge_sha") or "")):
        raise Keep("terminal proof missing")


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
    shapes = {"runs": rf"{stage}-[1-9]\d*\.out",
              "state": rf"(?:{stage}-[1-9]\d*\.(?:stamp|md|pid|prompt)|(?:{comments})\.md)"}
    for directory, shape in shapes.items():
        folder = direct(loc[directory])
        if not folder.exists():
            continue
        for path in folder.iterdir():
            if not re.fullmatch(re.escape(safe) + "-" + shape, path.name) or not direct(path).is_file():
                continue
            if path.suffix == ".pid":
                raw = path.read_text(encoding="utf-8").strip()
                if not raw.isdecimal() or pid_state(int(raw)) != "dead":
                    raise Keep("scratch pid live or unknown")
            yield path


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


def _pending(pending, key):
    for field in ("work", "spawned", "capped", "worktree_cleaned", "merges", "popped"):
        rows = pending.get(field, [])
        if not isinstance(rows, list):
            raise Blocked("pending records unreadable")
        for row in rows:
            if _pending_key(row) != key:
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


def _prepare(loc, cfg, key, led, pending):
    entry = led[key]
    eligible(key, entry, led, pending)
    repo, num = split_key(key)
    root = None
    if repo:
        owners = (cfg.get("owners") or {}).values()
        if repo.split("/")[0].casefold() not in {str(o).casefold() for o in owners}:
            raise Keep("unwatched owner")
        item_terminal(repo, num, entry)
        root = resources.clone_root(loc, repo)
    else:
        card_terminal(key, cfg)
    owner, wt = resources.worktree(loc, entry, _safe(key), root, _scan())
    spec = resources.local_spec(wt, num)
    files = sorted(scratch_files(loc, _safe(key)))
    protected = {canonical(e[f]) for k, e in led.items() if k != key
                 for f in ("run_out", "worktree") if e.get(f)}
    if any(canonical(path) in protected for path in [*files, wt] if path):
        raise Keep("resource referenced by another item")
    refs = None
    if repo:
        expected = f"factory-{repo.split('/')[1]}-{num}"
        branch = entry.get("branch") or expected
        if branch != expected or any(k != key and e.get("branch") == branch and
                                     k.casefold().startswith(repo.casefold() + "#") for k, e in led.items()):
            raise Keep("branch ownership ambiguous")
        refs = resources.branch_plan(root, repo, branch, entry, wt, _scan())
    return repo, root, owner, wt, spec, files, refs


def _execute(candidate, counts, apply):
    repo, root, owner, wt, spec, files, refs = candidate
    if refs:
        ref, local, remote, base, _default = refs
        if apply:
            resources.verify_origin(root, repo)
        counts["branches_remote"] += resources.delete_remote(root, ref, remote, apply)
    if wt:
        if apply:
            resources.git(owner, "worktree", "remove", "--force", str(wt))
            if wt.exists():
                raise Blocked("worktree remains")
        counts["worktrees_removed"] += 1
        counts["files_removed"] += int(spec is not None)
    if refs:
        counts["branches_local"] += resources.delete_local(root, ref, local, apply)
    for path in files:
        if apply:
            direct(path).unlink()
        counts["files_removed"] += 1


def plan(loc, cfg, apply=False):
    """Prepare without holding up the tick. Revalidate under its lock before writes."""
    counts = dict.fromkeys(("logs_purged", "ledger_purged", "pending_purged", "files_removed",
                            "worktrees_removed", "clones_removed", "branches_local",
                            "branches_remote", "blocked", "kept"), 0)
    lines = []
    result = {"counts": counts, "lines": lines}

    def failed(key, exc):
        blocked = not isinstance(exc, Keep) or isinstance(exc, Blocked)
        counts["blocked" if blocked else "kept"] += 1
        reason = str(exc) if isinstance(exc, Keep) else type(exc).__name__
        lines.append(f"cleanup {'blocked' if blocked else 'keep'} {key} {reason}")

    if apply and not authorized(loc):
        failed("apply", Blocked("daily/orchestrator authority required"))
        return result
    try:
        days = retention_days(cfg)
        kept, dropped = purge_log(loc["progress"], days, apply)
        counts["logs_purged"] = dropped
        lines.append(f"cleanup log-retention days={days:g} kept={kept} purged={dropped}")
        pending_path = Path(loc["state"], "pending.json")
        led, pending = _read(loc["ledger"]), _read(pending_path)
        if not all(isinstance(e, dict) for e in led.values()):
            raise Blocked("invalid ledger")
        prepared = {}
        for key in sorted(led):
            try:
                prepared[key] = _prepare(loc, cfg, key, led, pending)
            except resources.Quarantined as exc:
                # Recovery is a separate, restore-only pass. Never adopt an
                # occupied slot as a deletion candidate, even after a crash.
                if apply:
                    with factory_config.file_lock(Path(loc["state"], "scan.lock")):
                        if led != _read(loc["ledger"]) or pending != _read(pending_path):
                            raise Blocked("scan state changed during recovery")
                        eligible(key, led[key], led, pending)
                        resources.recover_clone(loc, split_key(key)[0])
                        lines.append(f"cleanup restored {key} interrupted quarantine; retry next run")
                failed(key, exc)
            except (Keep, OSError, TypeError, ValueError) as exc:
                failed(key, exc)
        if not prepared:
            return result
        lock = factory_config.file_lock(Path(loc["state"], "scan.lock")) if apply else nullcontext()
        with lock:
            if apply and (led != _read(loc["ledger"]) or pending != _read(pending_path)):
                raise Blocked("scan state changed; retry next run")
            finished = set()
            for key, candidate in prepared.items():
                try:
                    if apply:
                        # Re-probe pids, labels, pending work, paths, PR and OIDs;
                        # never execute a stale preview after waiting for the lock.
                        if candidate != _prepare(loc, cfg, key, led, pending):
                            raise Blocked("item evidence changed")
                    _execute(candidate, counts, apply)
                    finished.add(key)
                except (Keep, OSError, TypeError, ValueError) as exc:
                    failed(key, exc)
            for repo in sorted({prepared[k][0] for k in finished} - {""}):
                keys = {k for k in led if k.casefold().startswith(repo.casefold() + "#")}
                if not keys <= finished:
                    lines.append(f"cleanup keep-clone {repo} other ledger items")
                    continue
                _, root, _, _, _, _, refs = prepared[min(keys)]
                removed = [(prepared[k][3], prepared[k][6][0]) for k in keys]
                try:
                    counts["clones_removed"] += resources.remove_clone(
                        loc, repo, root, refs[3], removed, apply, refs[4])
                except (Keep, OSError, TypeError, ValueError) as exc:
                    finished.difference_update(keys)
                    failed(repo, exc)
            updated, removed = prune_pending(pending, finished)
            if apply and removed:
                factory_config.save_json(pending_path, updated)
            counts["pending_purged"] = removed
            if apply and finished:
                factory_config.save_json(loc["ledger"], {k: v for k, v in led.items() if k not in finished})
            counts["ledger_purged"] = len(finished)
    except (Keep, OSError, TypeError, ValueError, OverflowError) as exc:
        failed("state", exc)
    return result


def cleanup_event(counts, mode):
    return {"kind": "cleanup", "item": "", "stage": "cleanup", "worker": "hermes",
            "status": "blocked" if counts.get("blocked") else "ok",
            "note": f"mode={mode} " + " ".join(f"{k}={v}" for k, v in sorted(counts.items())),
            "actions": [f"cleanup:{k}={v}" for k, v in sorted(counts.items()) if v]}