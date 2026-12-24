#!/usr/bin/env python3
"""Copy the repo's canonical files into the Hermes runtime.

The repo is the source of truth; Hermes executes from the resolved runtime scripts directory
and loads skills from $HERMES_HOME/skills. The source is the MERGED default branch's blobs,
never the working tree: a dirty stage branch must not install unmerged code, and the drift
test must report drift against what was actually merged. Run this after merging a pull
request that changed the factory, and before trusting any behaviour claim.

  sync-runtime.py            # copy scripts + skill, read from the default branch
  sync-runtime.py --check    # report drift against those blobs without writing

Location precedence: FACTORY_REPO / HERMES_HOME env -> config.yaml paths: -> derived from
this script's own directory. No machine path in source; a missing config fails naming the
paths tried. Byte comparison and per-file copy semantics are unchanged; only where the bytes
come from is. Sync refuses when HEAD is not the default branch: zero files copied, zero
progress lines. --check is a report and never exits 1 for a non-default HEAD.
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import factory_config                                 # noqa: E402

# Source prefix in the default branch -> runtime destination key from resolve_locations().
SOURCE_DIRS = [
    ("scripts", "runtime_scripts"),
    ("skills/software-factory", "skill_dir"),
]

# Runtime directories that are never installed content: byte-code caches and git metadata.
# The runtime walk prunes them so a cached .py can never look like STRAY-RUNTIME (#9).
JUNK_DIRS = {"__pycache__", ".git"}


class SyncRefusedError(RuntimeError):
    """Sync would write from a checkout that is not the default branch, or would install
    content that was never merged. Raised before any file is copied."""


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
    return {
        "repo_root": repo_root,
        "hermes_home": hermes_home,
        "runtime_scripts": pick("runtime_scripts", os.path.join(hermes_home, "scripts")),
        "skill_dir": os.path.join(hermes_home, "skills", "software-factory"),
        "progress": pick("progress", os.path.join(repo_root, "logs", "progress.jsonl")),
        # Optional top-level key; empty means "discover from origin/HEAD".
        "default_branch": str(cfg.get("default_branch") or ""),
    }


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


def default_files(repo_root, default):
    """Inventory from the merged commit, not os.listdir: repo-relative blob paths."""
    ok, out = _git_text(repo_root, ["ls-tree", "-r", "--name-only", default, "--",
                                     "scripts", "skills/software-factory"])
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


def _dest_prefix(name):
    """Which SOURCE_DIRS entry a default-branch blob path belongs to."""
    for prefix, _dst in SOURCE_DIRS:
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


def _tracked_paths(repo_root):
    """Checkout files git TRACKS under SOURCE_DIRS (git ls-files), forward slashes.

    Drift is judged against tracked content only: an untracked local artifact
    (__pycache__/*.pyc, a scratch probe) can never be installed, because the sync reads
    blobs from the default branch, so treating it as drift blocks sync forever (review F1).
    """
    out = []
    for prefix, _dst in SOURCE_DIRS:
        ok, txt = _git_text(repo_root, ["ls-files", "--", prefix])
        if not ok:
            raise GitError(f"cannot list tracked files: git ls-files -- {prefix} failed ({txt})")
        out += [line for line in txt.splitlines() if line.strip()]
    # Junk never names a drift path, in either direction (same filter as default_files()).
    return [p for p in out if not any(part in JUNK_DIRS for part in p.split("/"))]


def _runtime_only(path, default_dirs):
    """Runtime files outside the installed inventory: byte-code caches, the runtime's own
    config, other skills' subdirectories (whatsapp-bridge/). Informational, never a sync
    blocker. A .py/.md in a directory the default branch actually has is real drift."""
    if not (path.endswith(".py") or path.endswith(".md")):
        return True
    d = os.path.dirname(path)
    return bool(d) and d not in default_dirs


def sync(check_only=False):
    """Copy default-branch blobs into the runtime; report drift against those blobs.

    Returns {changed, missing_in_default, stray_runtime, ignored_runtime, sha, default,
    head, refused, local_ref}. Refusal (off-default HEAD, tracked content that is not in
    <default>, a runtime .py/.md ahead of what was merged, or a default with no remote
    counterpart) happens BEFORE any copy, so a refused run touches zero files and logs zero
    progress lines. Untracked checkout artifacts and runtime-only files are reported, never
    refused.
    """
    paths = resolve_locations()
    repo_root = paths["repo_root"]
    default = resolve_default_branch(repo_root, paths["default_branch"])
    head = head_branch(repo_root)
    refused = _bare(head) != _bare(default)
    if refused and not check_only:
        raise SyncRefusedError(f"HEAD is on {head}, not {default}; refusing to sync")
    local_ref = not remote_backed(repo_root, default)
    if local_ref and not check_only:
        raise SyncRefusedError(f"{default} has no remote counterpart; refusing to sync")

    sha = default_sha(repo_root, default)
    names = default_files(repo_root, default)
    dest_of = {prefix: paths[key] for prefix, key in SOURCE_DIRS}
    default_set = set(names)
    default_dirs = {os.path.dirname(n).replace("\\", "/") for n in names}

    # Two blocking buckets, plus an informational one. Never silent skips.
    missing_in_default = sorted(p for p in _tracked_paths(repo_root) if p not in default_set)
    stray_runtime, ignored_runtime = [], []
    for prefix, dst in dest_of.items():
        if not os.path.isdir(dst):
            continue
        for rel in _walk_paths(dst):
            path = f"{prefix}/{rel}"
            if path in default_set:
                continue
            if _runtime_only(path, default_dirs):
                ignored_runtime.append(path)
            else:
                stray_runtime.append(path)
    stray_runtime = sorted(stray_runtime)
    # The runtime marker is generated by this sync, not a repo blob: it gets its own result key
    # and is never reported as noise.
    ignored_runtime = sorted(p for p in ignored_runtime
                             if os.path.basename(p) != factory_config.MARKER_NAME)
    if not check_only and (missing_in_default or stray_runtime):
        detail = (" ".join(f"MISSING-IN-DEFAULT {p}" for p in missing_in_default)
                  + " " + " ".join(f"STRAY-RUNTIME {p}" for p in stray_runtime)).strip()
        raise SyncRefusedError(f"unmerged content, nothing copied: {detail}")

    changed = []
    for name in sorted(names):
        prefix = _dest_prefix(name)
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

    # One explicit step, outside the SOURCE_DIRS blob loop: the runtime marker is GENERATED from
    # the merged config.yaml so the runtime copy resolves the factory config instead of Hermes'
    # own. It never aborts a sync that already installed scripts.
    marker = _sync_marker(repo_root, default, paths["runtime_scripts"], check_only)
    return {"changed": changed, "missing_in_default": missing_in_default,
            "stray_runtime": stray_runtime, "ignored_runtime": ignored_runtime,
            "sha": sha, "default": default, "head": head,
            "refused": refused, "local_ref": local_ref, "marker": marker}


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


def main():
    check = "--check" in sys.argv[1:]
    result = sync(check)
    if check:
        print("DRIFT " + (" ".join(result["changed"]) if result["changed"] else "none"))
        for rel in result["missing_in_default"]:
            print(f"MISSING-IN-DEFAULT {rel}")
        for rel in result["stray_runtime"]:
            print(f"STRAY-RUNTIME {rel}")
        for rel in result["ignored_runtime"]:
            print(f"IGNORED-RUNTIME {rel}")   # informational: never blocks a sync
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
