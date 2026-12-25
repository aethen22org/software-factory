#!/usr/bin/env python3
"""Copy the repo's canonical files into the Hermes runtime.

The repo is the source of truth; Hermes executes from the resolved runtime scripts directory
and loads skills from $HERMES_HOME/skills. The source is the MERGED default branch's blobs,
never the working tree: a dirty stage branch must not install unmerged code, and the drift
test must report drift against what was actually merged. Run this after merging a pull
request that changed the factory, and before trusting any behaviour claim.

  sync-runtime.py            # copy the declared sync surface, read from the default branch
  sync-runtime.py --check    # report drift against those blobs without writing
  sync-runtime.py --ping <repo#issue> [--dry-run]   # report USER-CONFIG drift to the owner;
                                                # --dry-run previews only: no comment, no rows

Which directories count is declarative, not hardcoded (#27 §1): config.yaml `sync_surface:`
maps repo prefix -> runtime destination key, and DEFAULT_SYNC_SURFACE in factory_config.py is
the fallback when a config declares none. Location precedence: FACTORY_REPO / HERMES_HOME env
-> config.yaml paths: -> derived from this script's own directory. No machine path in source;
a missing config fails naming the paths tried. Byte comparison and per-file copy semantics are
unchanged; only where the bytes come from is. Sync refuses when HEAD is not the default
branch: zero files copied, zero progress lines. --check is a report and never exits 1 for a
non-default HEAD.

Ownership (#27 §2): a runtime file under a destination that the repo does not own is
USER-CONFIG — reported, never copied over, never a sync refusal. Only repo-owned content
ahead of the merged default branch (MISSING-IN-DEFAULT / STRAY-RUNTIME) refuses, so a user's
own file can never block upgrades forever. The factory asks, it never decides (§3): --ping
posts one bot-marked comment naming each file and the decision needed, and appends one
kind=drift line per file — but only when there is user-owned drift to ask about, so a clean
runtime gets no comment at all. --dry-run previews the report and writes nothing: neither a
comment nor a job-log row. Nothing here writes to a user-owned path.
"""
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import factory_config                                 # noqa: E402

# Source prefix in the default branch -> runtime destination key from resolve_locations().
# Config-driven (#27 §1); this list is only the fallback for a config with no sync_surface.
DEFAULT_SURFACE = factory_config.DEFAULT_SYNC_SURFACE

# Runtime directories that are never installed content: byte-code caches and git metadata.
# The runtime walk prunes them so a cached .py can never look like STRAY-RUNTIME (#9).
JUNK_DIRS = {"__pycache__", ".git"}


class SyncRefusedError(RuntimeError):
    """Sync would write from a checkout that is not the default branch, would install
    content that was never merged, or a declared destination resolves to nothing. Raised
    before any file is copied."""


class GitError(RuntimeError):
    """A git command the sync depends on failed; the message names what was tried."""


def _derived_repo_root():
    """Repo root from where this script lives: dirname(dirname(realpath(__file__)))."""
    return factory_config.derived_repo_root(__file__)


def _default_hermes_home():
    return factory_config.default_hermes_home()


def _expand(value, resolved):
    """Fill {key} placeholders from already-resolved keys; an unknown placeholder is an error."""
    return factory_config._expand(value, resolved)


def parse_config(path):
    """Stdlib-only YAML subset (see factory_config.parse_config); module alias for callers."""
    return factory_config.parse_config(path)


def _surface(cfg):
    """Declared sync surface (see factory_config.sync_surface): sorted, so report lines
    stay byte-stable across ticks."""
    return factory_config.sync_surface(cfg)


def resolve_locations():
    """env -> config paths: -> derived. Returns repo root, hermes home, runtime destinations.

    Acceptance is the shared rule (factory_config.find_config): only a config declaring owners
    or gate_owner counts, so a runtime copy never accepts Hermes' own config.yaml.
    """
    derived_root = _derived_repo_root()
    _config_path, cfg = factory_config.find_config(__file__)
    block = cfg.get("paths")
    block = block if isinstance(block, dict) else {}
    resolved = {"local_root": cfg.get("local_root") or derived_root}

    def pick(key, default):
        value = block.get(key) or ""          # empty in config = use the derived default
        if value:
            value = _expand(value, resolved)
        chosen = os.environ.get(
            {"repo_root": "FACTORY_REPO", "config": "FACTORY_CONFIG",
             "progress": "FACTORY_PROGRESS", "hermes_home": "HERMES_HOME"}.get(key, "")) or value or default
        resolved[key] = chosen
        return chosen

    repo_root = pick("repo_root", derived_root)
    hermes_home = pick("hermes_home", _default_hermes_home())
    paths = {
        "repo_root": repo_root,
        "hermes_home": hermes_home,
        "runtime_scripts": pick("runtime_scripts", os.path.join(hermes_home, "scripts")),
        "skill_dir": os.path.join(hermes_home, "skills", "software-factory"),
        "progress": pick("progress", os.path.join(repo_root, "logs", "progress.jsonl")),
        # Optional top-level key; empty means "discover from origin/HEAD".
        "default_branch": str(cfg.get("default_branch") or ""),
    }
    surface = _surface(cfg)
    destinations = {}
    for prefix, key in surface:
        if key not in paths:
            raise SyncRefusedError(
                f"sync_surface {prefix} declares destination '{key}', which resolves to "
                f"none of: {', '.join(sorted(paths))}; add it under paths:")
        destinations[prefix] = paths[key]
    paths["surface"] = surface
    paths["destinations"] = destinations
    return paths


def _git(repo_root, args):
    """git -C <repo> <args> -> (ok, stdout bytes | stderr text). Bytes, never text: blob
    content must survive a non-UTF-8 file without a decode error."""
    try:
        p = subprocess.run(["git", "-C", repo_root] + list(args), capture_output=True)
    except Exception as e:                                   # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
    if p.returncode != 0:
        return False, (p.stderr or p.stdout).decode("utf-8", "replace").strip()[:300]
    return True, p.stdout


def _git_text(repo_root, args):
    """Same call as _git, decoded: a failure message is already text, stdout is bytes."""
    ok, out = _git(repo_root, args)
    text = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out)
    return ok, text.strip()


def _bare(ref):
    """refs/remotes/origin/main, origin/main and refs/heads/main all compare as 'main'."""
    out = str(ref)
    while True:
        for pre in ("refs/remotes/", "refs/heads/", "origin/"):
            if out.startswith(pre):
                out = out[len(pre):]
                break
        else:
            return out


def resolve_default_branch(repo_root, cfg_default=""):
    """origin/HEAD -> config.yaml default_branch -> literal "main". Never raises.

    Same precedence as factory-scan.default_ref, so the sync and the worker worktrees can
    never disagree about which branch is canonical (review F4).
    """
    ok, ref = _git_text(repo_root, ["symbolic-ref", "refs/remotes/origin/HEAD"])
    if ok and ref.startswith("refs/remotes/"):
        return ref[len("refs/remotes/"):]
    if cfg_default:
        return str(cfg_default)
    return "main"


def remote_backed(repo_root, default):
    """True when <default> has a remote counterpart. A ref that exists only as a local branch
    was never merged, so syncing from it would install unmerged code."""
    if default.startswith("refs/remotes/") or default.startswith("origin/"):
        return True
    ok, _out = _git_text(repo_root, ["rev-parse", "--verify", "refs/remotes/origin/" + default])
    return ok


def default_sha(repo_root, default):
    """40-hex revision the sync copies from; carried in the progress note."""
    ok, sha = _git_text(repo_root, ["rev-parse", default])
    if not ok or len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha.lower()):
        raise GitError(f"cannot resolve {default}: git rev-parse failed ({sha})")
    return sha


def default_files(repo_root, default, surface=None):
    """Inventory from the merged commit, not os.listdir: repo-relative blob paths.

    Only the declared sync_surface prefixes are inventoried (#27 §1): an undeclared repo dir
    is never installed, and a new routine dir becomes installable by declaring it, not by
    editing this code.
    """
    prefixes = [p for p, _dst in (surface or DEFAULT_SURFACE)]
    ok, out = _git_text(repo_root, ["ls-tree", "-r", "--name-only", default, "--"] + prefixes)
    if not ok:
        raise GitError(f"cannot list {default}: git ls-tree failed ({out})")
    names = [line for line in out.splitlines() if line.strip()]
    # Same prune as _walk_paths(): junk committed on the default branch must never be
    # installed into the runtime, nor counted as a real changed blob (#9 review F1).
    return [n for n in names if not any(part in JUNK_DIRS for part in n.split("/"))]


def head_branch(repo_root):
    """HEAD as a branch name, or detached:<sha> when symbolic-ref HEAD does not resolve."""
    ok, ref = _git_text(repo_root, ["symbolic-ref", "HEAD"])
    if ok and ref.startswith("refs/heads/"):
        return ref[len("refs/heads/"):]
    ok2, sha = _git_text(repo_root, ["rev-parse", "--short", "HEAD"])
    return f"detached:{sha}" if ok2 else "unknown"


def _dest_prefix(name, surface):
    """Which sync_surface entry a default-branch blob path belongs to."""
    for prefix, _dst in surface:
        if name == prefix or name.startswith(prefix + "/"):
            return prefix
    return None


def _walk_paths(base):
    """Regular files under base, paths relative to base with forward slashes.

    Junk dirs (JUNK_DIRS) are pruned via dirs[:] so os.walk never descends into them and
    they are never reported: byte-code caches and .git are not installed content, so a
    cached ghost.py must not reach STRAY-RUNTIME and refuse sync forever (#9). followlinks
    stays False, and os.path.isfile() skips a broken symlink instead of reading it.
    """
    out = []
    for root, dirs, files in os.walk(base, followlinks=False):
        dirs[:] = [d for d in dirs if d not in JUNK_DIRS]
        for f in files:
            full = os.path.join(root, f)
            if not os.path.isfile(full):
                continue
            out.append(os.path.relpath(full, base).replace("\\", "/"))
    return out


def _tracked_paths(repo_root, surface=None):
    """Checkout files git TRACKS under the declared surface prefixes (git ls-files), forward
    slashes.

    Drift is judged against tracked content only: an untracked local artifact
    (__pycache__/*.pyc, a scratch probe) can never be installed, because the sync reads
    blobs from the default branch, so treating it as drift blocks sync forever (review F1).
    """
    out = []
    for prefix, _dst in (surface or DEFAULT_SURFACE):
        ok, txt = _git_text(repo_root, ["ls-files", "--", prefix])
        if not ok:
            raise GitError(f"cannot list tracked files: git ls-files -- {prefix} failed ({txt})")
        out += [line for line in txt.splitlines() if line.strip()]
    # Junk never names a drift path, in either direction (same filter as default_files()).
    return [p for p in out if not any(part in JUNK_DIRS for part in p.split("/"))]


def _runtime_only(path, default_dirs):
    """Runtime content the repo never installed: byte-code caches, the runtime's own config,
    other skills' subdirectories (whatsapp-bridge/), hand-made files.

    Ownership, not noise (#27 §2): these are reported as USER-CONFIG and never written, never
    refused. A .py/.md in a directory the default branch actually has IS repo-owned drift.
    """
    if not (path.endswith(".py") or path.endswith(".md")):
        return True
    d = os.path.dirname(path)
    return bool(d) and d not in default_dirs


def sync(check_only=False):
    """Copy default-branch blobs into the runtime; report drift against those blobs.

    Returns {changed, missing_in_default, stray_runtime, user_config, sha, default,
    head, refused, local_ref, marker, surface, destinations}. Refusal (off-default HEAD,
    tracked content that is not in <default>, repo-owned runtime content ahead of what was
    merged, or a default with no remote counterpart) happens BEFORE any copy, so a refused
    run touches zero files and logs zero progress lines. Untracked checkout artifacts and
    user-owned runtime files are reported, never refused (#27 §2).
    """
    paths = resolve_locations()
    repo_root = paths["repo_root"]
    surface = paths["surface"]
    default = resolve_default_branch(repo_root, paths["default_branch"])
    head = head_branch(repo_root)
    refused = _bare(head) != _bare(default)
    if refused and not check_only:
        raise SyncRefusedError(f"HEAD is on {head}, not {default}; refusing to sync")
    local_ref = not remote_backed(repo_root, default)
    if local_ref and not check_only:
        raise SyncRefusedError(f"{default} has no remote counterpart; refusing to sync")

    sha = default_sha(repo_root, default)
    names = default_files(repo_root, default, surface)
    dest_of = paths["destinations"]
    default_set = set(names)
    default_dirs = {os.path.dirname(n).replace("\\", "/") for n in names}

    # Two blocking buckets (repo-owned only), plus an informational ownership bucket.
    # Never silent skips.
    missing_in_default = sorted(p for p in _tracked_paths(repo_root, surface) if p not in default_set)
    stray_runtime, user_config = [], []
    # One walk per destination: several prefixes can share one destination (a routine dir
    # installed beside the scripts), so every prefix owning that dir gets a chance to match the
    # file before it is called drift. Walking per prefix would report the same file twice.
    dest_prefixes = {}
    for prefix, dst in dest_of.items():
        dest_prefixes.setdefault(dst, []).append(prefix)
    for dst, prefixes in dest_prefixes.items():
        if not os.path.isdir(dst):
            continue
        for rel in _walk_paths(dst):
            candidates = [f"{p}/{rel}" for p in prefixes]
            if any(c in default_set for c in candidates):
                continue                        # installed blob, byte-compared below
            owned = [c for c in candidates if not _runtime_only(c, default_dirs)]
            if owned:
                stray_runtime.append(owned[0])  # repo-owned content ahead of what was merged
            else:
                user_config.append(candidates[0])   # user-owned: named under the first prefix
    stray_runtime = sorted(stray_runtime)
    # The runtime marker is generated by this sync, not a repo blob: it gets its own result key
    # and is never reported as noise.
    user_config = sorted(p for p in user_config
                         if os.path.basename(p) != factory_config.MARKER_NAME)
    if not check_only and (missing_in_default or stray_runtime):
        detail = (" ".join(f"MISSING-IN-DEFAULT {p}" for p in missing_in_default)
                  + " " + " ".join(f"STRAY-RUNTIME {p}" for p in stray_runtime)).strip()
        raise SyncRefusedError(f"unmerged content, nothing copied: {detail}")

    changed = []
    for name in sorted(names):
        prefix = _dest_prefix(name, surface)
        if prefix is None:
            continue
        ok, blob = _git(repo_root, ["show", f"{default}:{name}"])
        if not ok:
            raise GitError(f"git show {default}:{name} failed ({blob})")
        rel = name[len(prefix) + 1:]
        dst = os.path.join(dest_of[prefix], rel)
        if os.path.isfile(dst) and open(dst, "rb").read() == blob:
            continue
        changed.append(name)
        if not check_only:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as fh:
                fh.write(blob)

    # One explicit step, outside the blob loop: the runtime marker is GENERATED from the
    # merged config.yaml so the runtime copy resolves the factory config instead of Hermes'
    # own. It never aborts a sync that already installed scripts.
    marker = _sync_marker(repo_root, default, paths["runtime_scripts"], check_only)
    return {"changed": changed, "missing_in_default": missing_in_default,
            "stray_runtime": stray_runtime, "user_config": user_config,
            "sha": sha, "default": default, "head": head,
            "refused": refused, "local_ref": local_ref, "marker": marker,
            "surface": surface, "destinations": dest_of}


def _sync_marker(repo_root, default, runtime_scripts, check_only=False):
    """Marker state vs the merged blob: copied | unchanged | drift | missing | failed: <msg>."""
    marker_path = os.path.join(runtime_scripts, factory_config.MARKER_NAME)
    ok, blob = _git(repo_root, ["show", f"{default}:config.yaml"])
    if not ok:
        return f"failed: git show {default}:config.yaml ({blob})"
    if not isinstance(blob, bytes):
        return f"failed: unreadable blob ({type(blob).__name__})"
    if not os.path.isdir(runtime_scripts):
        if check_only:
            return "missing"
        try:
            os.makedirs(runtime_scripts, exist_ok=True)
        except OSError as e:
            return f"failed: {e}"
    have = None
    if os.path.isfile(marker_path):
        with open(marker_path, "rb") as fh:
            have = fh.read()
    if have == blob:
        return "unchanged"
    if have is None:
        if check_only:
            return "missing"
    else:
        if check_only:
            return "drift"
    try:
        with open(marker_path, "wb") as fh:
            fh.write(blob)
        return "copied"
    except OSError as e:
        return f"failed: {e}"


def json_line(d):
    return json.dumps(d, sort_keys=True) + "\n"


def _runtime_file(path, dest_of):
    """Runtime bytes behind a repo-relative surface path, as a size summary only: a drift
    report must not dump the owner's file content into an issue comment or the job log."""
    prefix, _sep, rel = path.partition("/")
    full = os.path.join(dest_of.get(prefix, ""), rel)
    if not os.path.isfile(full):
        return "absent from runtime"
    try:
        return f"present ({os.path.getsize(full)} bytes)"
    except OSError as e:
        return f"present (unreadable: {type(e).__name__})"


def ping_report(item, result, dest_of):
    """Owner-facing drift report (#27 §3): every user-owned runtime file, the decision needed.

    Sorted by path, no timestamps, and the last line is the bot marker — comments are posted
    with the owner's own token, so without the marker a comment quoting a gate phrase would
    read as the owner's approval.
    """
    files = sorted(result["user_config"])
    lines = [f"Runtime drift needs your decision for {item}: {len(files)} user-owned "
             "file(s) under the sync surface. The repo never writes these; nothing was "
             "copied by this report.", ""]
    for path in files:
        lines.append(f"USER-CONFIG {path} - repo: absent from {result['default']}; "
                     f"runtime: {_runtime_file(path, dest_of)}")
    lines.append("")
    lines.append("Decide per file: keep-runtime (leave it; sync ignores it forever) or "
                 "adopt-repo (commit it in the repo so sync owns the bytes). To install a "
                 "new routine dir, declare it in config.yaml sync_surface.")
    lines.append("<!-- factory-bot -->")
    return "\n".join(lines)


def log_drift(item, result, dest_of, progress):
    """One kind=drift line per surfaced user-owned file, appended sorted by file so repeat
    runs stay comparable (#27 §3). Returns how many lines were written."""
    rows = []
    for path in sorted(result["user_config"]):
        rows.append({"ts": datetime.now(timezone.utc).isoformat(), "kind": "drift",
                     "item": item, "file": path,
                     "repo_state": f"absent from {result['default']}",
                     "runtime_state": _runtime_file(path, dest_of),
                     "decision": "pending"})
    if rows:
        os.makedirs(os.path.dirname(progress), exist_ok=True)
        with open(progress, "a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json_line(row))
    return len(rows)


def _gh_repo_number(item):
    """'aethen22org/software-factory#27' -> (repo, '27')."""
    repo, _sep, num = str(item).partition("#")
    return repo.strip(), num.strip()


def post_ping(item, body):
    """Post the drift report as a bot-marked issue comment. Orchestrator-invoked only."""
    repo, num = _gh_repo_number(item)
    if not repo or not num.isdigit():
        raise SyncRefusedError(f"--ping needs an item like repo#issue, got {item}")
    path = ""
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
            fh.write(body)
            path = fh.name
        p = subprocess.run(["gh", "--repo", repo, "issue", "comment", num, "--body-file", path],
                           capture_output=True)
        if p.returncode != 0:
            raise GitError(f"gh issue comment failed: "
                           f"{(p.stderr or p.stdout).decode('utf-8', 'replace').strip()[:200]}")
        return True
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def _opt(args, flag):
    """Value following <flag> in argv, or None when the flag is absent."""
    if flag in args:
        i = args.index(flag)
        if i + 1 < len(args):
            return args[i + 1]
        raise SyncRefusedError(f"{flag} needs a value")
    return None


def main():
    args = sys.argv[1:]
    check = "--check" in args
    item = _opt(args, "--ping")
    # --ping reports and asks: it runs the check path so no runtime content is ever written.
    result = sync(check or item is not None)
    if item is not None:
        dest_of = result["destinations"]
        files = sorted(result["user_config"])
        dry = "--dry-run" in args
        if not files:
            # §3 asks only when drift touches user-owned content. With nothing user-owned there
            # is no decision to make, so a clean runtime gets no comment at all (#29 review F2).
            print(f"drift-pinged item={item} user_config=0 comment=none")
            return
        body = ping_report(item, result, dest_of)
        # A dry-run previews the report: it writes neither the comment nor the job log, so a
        # preview cannot append drift rows the owner was never shown and inflate the daily
        # review's pending_user_decisions (#29 review F1).
        if not dry:
            log_drift(item, result, dest_of, resolve_locations()["progress"])
        if dry:
            print(body)
        else:
            post_ping(item, body)
        print(f"drift-pinged item={item} user_config={len(files)}"
              + (" dry-run=yes drift_rows=0" if dry else ""))
        return
    if check:
        print("DRIFT " + (" ".join(result["changed"]) if result["changed"] else "none"))
        for rel in result["missing_in_default"]:
            print(f"MISSING-IN-DEFAULT {rel}")
        for rel in result["stray_runtime"]:
            print(f"STRAY-RUNTIME {rel}")
        for rel in result["user_config"]:
            print(f"USER-CONFIG {rel}")   # informational: user-owned, never written, never blocks
        if result["local_ref"]:
            print(f"LOCAL-REF {result['default']} has no remote counterpart: sync would refuse")
        if result["refused"]:
            print(f"HEAD {result['head']} != {result['default']}")
        # Reports, never refusals: the marker is generated by sync, so drift here is diagnosable.
        if result["marker"] == "drift":
            print(f"MARKER-DRIFT {factory_config.MARKER_NAME} differs from "
                  f"{result['default']}:config.yaml")
        elif result["marker"] == "missing":
            print(f"MARKER-MISSING {factory_config.MARKER_NAME} absent from runtime scripts")
        return
    progress = resolve_locations()["progress"]
    os.makedirs(os.path.dirname(progress), exist_ok=True)
    note = (f"copied {' '.join(result['changed'])} from {result['sha']}"
            if result["changed"] else f"unchanged from {result['sha']}")
    if result["marker"] not in ("unchanged", None):
        note = note + f"; marker {result['marker']}"
    with open(progress, "a", encoding="utf-8") as fh:
        fh.write(json_line({"ts": datetime.now(timezone.utc).isoformat(), "kind": "sync",
                            "item": "runtime", "stage": "sync", "status": "ok", "note": note}))
    print("synced " + (" ".join(result["changed"]) if result["changed"] else
                       "nothing (runtime already matches the merged default branch)"))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                                   # noqa: BLE001
        print(f"SYNC-FAILED {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
