#!/usr/bin/env python3
"""Copy the repo's canonical files into the Hermes runtime.

The repo is the source of truth; Hermes executes from the resolved runtime scripts directory
and loads skills from $HERMES_HOME/skills. The source is the MERGED default branch's blobs,
never the working tree: a dirty stage branch must not install unmerged code, and the drift
test must report drift against what was actually merged. Run this after merging a pull
request that changed the factory, and before trusting any behaviour claim.

  sync-runtime.py            # copy the declared sync surface, read from the default branch
  sync-runtime.py --check    # report drift against those blobs without writing
  sync-runtime.py --writers-stopped (--preserve-untracked | --restore-untracked)
                             # one-time #45 rollout around a control-plane update: snapshot the
                             # local-only log and specs that an older checkout still tracks, then
                             # put them back afterwards. Orchestrator-only; installs nothing.
  sync-runtime.py --ping <repo#issue> [--dry-run]   # ask about owner files and live drift;
                                                # --dry-run previews only: no comment, no rows

Which directories count is declarative, not hardcoded (#27 §1): config.yaml `sync_surface:`
maps repo prefix -> runtime destination key, and DEFAULT_SYNC_SURFACE in factory_config.py is
the fallback when a config declares none. Location precedence: FACTORY_REPO / HERMES_HOME env
-> config.yaml paths: -> derived from this script's own directory. No machine path in source;
a missing config fails naming the paths tried. Byte comparison and per-file copy semantics are
unchanged; only where the bytes come from is. Sync refuses when HEAD is not the default
branch: zero files copied, zero progress lines. --check is a report and never exits 1 for a
non-default HEAD.

Ownership (#27, #35): refuse unsafe mappings and unmerged content before copying. Unmapped
owner files and live assertion drift are report-only. The orchestrator's --ping asks about
those decisions in one bot-marked comment and appends one kind=drift line per group. A clean
runtime gets no comment. --dry-run previews only. No operation edits the live stores.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import factory_config                                 # noqa: E402
import log_enrich                                     # noqa: E402
import runtime_surface                                # noqa: E402

# Source prefix in the default branch -> runtime destination key from resolve_locations().
# Config-driven (#27 §1); this list is only the fallback for a config with no sync_surface.
DEFAULT_SURFACE = factory_config.DEFAULT_SYNC_SURFACE
HEADS_PREFIX = "refs/heads/"
ENV_TEMPLATE = ".env.example"

# Runtime directories that are never installed content: byte-code caches and git metadata.
# The runtime walk prunes them so a cached .py can never look like STRAY-RUNTIME (#9).
JUNK_DIRS = {"__pycache__", ".git"}
PROTECTED_DESTINATIONS = {"config.yaml", ".env", "cron", "runtime"}
RUNTIME_EXCEPTION = ("runtime", "software-factory")
DRIFT_DETAIL_LIMIT = 20
_YAML_KEY = re.compile(r'''(?:-\s+)?(?:[\w.-]+|"[^"]*"|'[^']*'):(?:\s|$)''')
_ENV_KEY = re.compile(r"^[ \t]*(?:export[ \t]+)?[\w.-]+[ \t]*=", re.M)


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


def _resolve_paths(cfg, derived_root):
    block = cfg.get("paths")
    block = block if isinstance(block, dict) else {}
    paths = {"local_root": factory_config.directory_path(cfg.get("local_root") or derived_root)}
    overrides = {"repo_root": "FACTORY_REPO", "config": "FACTORY_CONFIG",
                 "progress": "FACTORY_PROGRESS", "ledger": "FACTORY_LEDGER",
                 "hermes_home": "HERMES_HOME"}
    defaults = {
        "repo_root": derived_root, "hermes_home": _default_hermes_home(),
        "runtime_scripts": "{hermes_home}/scripts",
        "skill_dir": "{hermes_home}/skills/software-factory",
        "progress": "{repo_root}/logs/progress.jsonl",
    }
    # Resolve references before their consumers even for out-of-order declarations.
    def resolve(key, chain=()):
        if key in paths:
            return
        if key in chain or (key not in block and key not in defaults):
            raise ValueError(f"unresolved placeholder in config paths: {{{key}}}")
        value = ((os.environ.get(overrides[key]) if key in overrides else None)
                 or block.get(key) or defaults.get(key, ""))
        for ref in re.findall(r"\{([^{}]+)\}", str(value)):
            resolve(ref, chain + (key,))
        paths[key] = factory_config.location_path(key, _expand(value, paths))

    for key in (*defaults, *block):
        resolve(key)
    return paths


def resolve_locations(cfg=None):
    """env -> config paths: -> derived. Returns repo root, hermes home, runtime destinations.

    Acceptance is the shared rule (factory_config.find_config): only a config declaring owners
    or gate_owner counts, so a runtime copy never accepts Hermes' own config.yaml.
    """
    derived_root = _derived_repo_root()
    if cfg is None:
        _config_path, cfg = factory_config.find_config(__file__)
    paths = _resolve_paths(cfg, derived_root)
    surface = _surface(cfg)
    assertions = factory_config.assert_surface(cfg)
    for prefix, key in surface + assertions:
        if not paths.get(key):
            raise SyncRefusedError(
                f"surface {prefix} declares destination '{key}', which resolves to "
                f"none of: {', '.join(sorted(paths))}; add it under paths:")
        if any(part in ("", ".", "..", ".env") for part in prefix.split("/")) or "\\" in prefix:
            raise SyncRefusedError(f"invalid surface path {prefix}")
    paths["default_branch"] = str(cfg.get("default_branch") or "")
    paths["assert_surface"] = assertions
    paths["surface"] = surface
    paths["destinations"] = {prefix: paths[key] for prefix, key in surface}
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
        for pre in ("refs/remotes/", HEADS_PREFIX, "origin/"):
            if out.startswith(pre):
                out = out[len(pre):]
                break
        else:
            return out


HEX40 = "0123456789abcdef"


def _is_sha(value):
    return len(value) == 40 and all(c in HEX40 for c in value.lower())


def remote_head(repo_root):
    """origin's own default branch and its commit, asked of the remote (#35 F1).

    `git ls-remote --symref origin HEAD` is the only authority for which branch is canonical.
    The checkout, its refs/remotes/origin/HEAD and config.yaml default_branch are all
    writable by a stage branch, so none of them may decide what gets installed. A remote HEAD
    whose symref target has no commit prints nothing, which reads as unverifiable.
    Returns (branch, sha), ("", "") when unverifiable.
    """
    ok, out = _git_text(repo_root, ["ls-remote", "--symref", "origin", "HEAD"])
    if not ok:
        return "", ""
    branch = sha = ""
    for line in out.splitlines():
        left, _sep, name = line.partition("\t")
        if name.strip() != "HEAD":
            continue
        ref = left.strip()
        if ref.startswith("ref: refs/heads/"):
            branch = ref[len("ref: refs/heads/"):]
        elif _is_sha(ref):
            sha = ref
    if branch and not _is_sha(sha):
        sha = remote_commit(repo_root, branch)
    return branch, sha


def remote_commit(repo_root, default):
    """Live commit of refs/heads/<default> on origin; "" when the branch is absent remotely.

    Never a local or remote-tracking ref: a stale tracking ref could pass a staleness check
    while origin already moved (#35 F4).
    """
    ok, out = _git_text(repo_root, ["ls-remote", "origin", HEADS_PREFIX + default])
    if not ok or not out:
        return ""
    first = out.splitlines()[0].split()[0]
    return first if _is_sha(first) else ""


def resolve_default_branch(repo_root, cfg_default=""):
    """The verified remote default wins; config only fills a gap when origin is unreadable.

    Never raises. A config default_branch that disagrees with origin HEAD is a refusal in
    sync(), not a silent override: a pushed topic branch naming itself must never satisfy the
    install checks (#35 F1). factory-scan.default_ref keeps its own precedence for worktree
    start points, which is only ever a start point, never a write grant.
    """
    branch, _sha = remote_head(repo_root)
    if branch:
        return branch
    if cfg_default:
        return str(cfg_default)
    return "main"


def remote_backed(repo_root, default):
    """True when <default> exists on origin itself. A ref that exists only locally (or only as
    a stale tracking ref) was never merged, so syncing from it would install unmerged code."""
    return bool(remote_commit(repo_root, default))


def commit_present(repo_root, sha):
    """The pinned remote commit must be readable locally, or its blobs cannot be copied."""
    ok, _out = _git_text(repo_root, ["cat-file", "-e", sha + "^{commit}"])
    return ok


def refresh_remote(repo_root, default):
    """Fetch origin's default branch so the pinned commit's objects exist locally (#35 F4)."""
    ok, err = _git_text(repo_root, ["fetch", "-q", "origin", HEADS_PREFIX + default])
    return ok, err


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
    ok, out = _git(repo_root, ["--literal-pathspecs", "ls-tree", "-rz", "--name-only",
                               default, "--"] + prefixes)
    if not ok:
        raise GitError(f"cannot list {default}: git ls-tree failed ({out})")
    names = out.decode("utf-8").strip("\0").split("\0") if out else []
    # Same prune as _walk_paths(): junk committed on the default branch must never be
    # installed into the runtime, nor counted as a real changed blob (#9 review F1).
    return [n for n in names if not any(part in JUNK_DIRS for part in n.split("/"))]


# #45 review-2 F21: logs/ and docs/specs/ became local-only. A checkout that still TRACKS
# them loses its live job log when it moves to the merged head: git deletes a clean tracked
# file that the new commit does not have, and an appended local file makes the update refuse
# instead ("local changes would be overwritten"). The orchestrator snapshots before the
# update and restores after it - reversible, byte-verified, and never a silent loss.
UNTRACKED_MIGRATION = ("logs", "docs/specs")


def _tracked_names(repo_root, ref, prefixes):
    """Blob paths git TRACKS in commit <ref> under <prefixes>; forward slashes, junk pruned."""
    ok, out = _git(repo_root, ["--literal-pathspecs", "ls-tree", "-r", "-z", "--name-only",
                               ref, "--"] + list(prefixes))
    if not ok:
        raise GitError(f"cannot list {ref}: git ls-tree failed ({out})")
    names = out.decode("utf-8", "replace").strip("\0").split("\0") if out else []
    return [n for n in names if n and not any(part in JUNK_DIRS for part in n.split("/"))]


def _migration_path(root, rel):
    """Validate both sides, including existing parents and the last component."""
    path = Path(root).absolute()
    if any(runtime_surface.redirected(p) for p in (path, *path.parents)):
        raise SyncRefusedError("redirected migration root")
    for part in rel.split("/"):
        if (part in ("", ".", "..", ".env") or part.endswith((" ", ".")) or ":" in part
                or "\\" in part or getattr(os.path, "isreserved", lambda p: False)(part)):
            raise SyncRefusedError("invalid migration path")
        path /= part
        if not _inside(root, path) or runtime_surface.redirected(path):
            raise SyncRefusedError("redirected migration path")
    return path


def _migration_dir(repo_root):
    return _migration_path(repo_root, "state/untrack-migration")


@contextmanager
def _migration_lock(root):
    # Pre-upgrade writers don't know either lock. They must be stopped before
    # preserve and remain stopped through checkout, verification and restore.
    with factory_config.file_lock(_migration_path(root, "state/scan.lock")), \
            factory_config.file_lock(_migration_path(root, "logs/progress.jsonl.lock")):
        yield


def _file_id(path):
    info = path.stat()
    if not path.is_file() or not info.st_ino:
        raise SyncRefusedError("missing migration file identity")
    return [info.st_dev, info.st_ino]


def _migration_files(root, source, incoming):
    if not isinstance(source, str) or not _is_sha(source) or not _git(
            root, ["merge-base", "--is-ancestor", source, incoming])[0]:
        raise SyncRefusedError("migration requires a fast-forward")
    return (set(_tracked_names(root, source, UNTRACKED_MIGRATION)) -
            set(_tracked_names(root, incoming, UNTRACKED_MIGRATION)))


def incoming_sha(repo_root, default):
    """origin's commit for <default>, present locally. The orchestrator fetches first (#35 F4);
    a remote tip this clone cannot read is a refusal, never a guess."""
    sha = remote_commit(repo_root, default)
    if not sha:
        raise SyncRefusedError(f"{default} has no remote counterpart: nothing to migrate to")
    if not commit_present(repo_root, sha):
        raise SyncRefusedError(f"{sha} of {default} is not present locally: git fetch origin first")
    return sha


def preserve_untracked(repo_root, default):
    """Journal file identities BEFORE moving anything. Rename the live file itself:
    late bytes travel with it; there is no read/copy/unlink window."""
    with _migration_lock(repo_root):
        return _migrate(repo_root, default, restore=False)


def restore_untracked(repo_root, default):
    """Restore only the recorded files, never whatever happens to be in state/."""
    with _migration_lock(repo_root):
        return _migrate(repo_root, default, restore=True)


def _migration_inventory(repo_root, allowed):
    files = {}
    for rel in sorted(allowed):
        target = _migration_path(repo_root, rel)
        if target.exists():
            files[rel] = {"id": _file_id(target)}
    return files


def _migration_journal(repo_root, default, home, manifest, head, restore):
    if not home.exists():
        incoming = incoming_sha(repo_root, default)
        allowed = _migration_files(repo_root, head, incoming)
        if not _git(repo_root, ["diff", "--cached", "--quiet", "HEAD", "--", *UNTRACKED_MIGRATION])[0]:
            raise SyncRefusedError("staged migration paths")
        files = _migration_inventory(repo_root, allowed)
        home.mkdir(mode=0o700)
        journal = {"source": head, "incoming": incoming, "files": files}
        factory_config.save_json(manifest, journal)
    else:
        journal = json.loads(manifest.read_text(encoding="utf-8"))
        files, incoming = journal["files"], journal["incoming"]
        if (not isinstance(files, dict) or not isinstance(incoming, str) or not _is_sha(incoming)
                or head != (incoming if restore else journal["source"])
                or (not restore and incoming != incoming_sha(repo_root, default))):
            raise SyncRefusedError("migration checkout changed; retain snapshot")
        allowed = _migration_files(repo_root, journal["source"], incoming)
    if files.keys() - allowed:
        raise SyncRefusedError("unowned migration entry")
    return journal


def _migration_snapshot(target, backup, rel, record, restore):
    if not restore and not backup.exists():
        if "sha256" in record or _file_id(target) != record["id"]:
            raise SyncRefusedError(f"migration source changed: {rel}")
        backup.parent.mkdir(parents=True, exist_ok=True)
        target.rename(backup)
    # If interrupted immediately after either rename, the original inode
    # proves which side owns the file. Never adopt a recreated log on retry.
    current = backup if backup.exists() else target
    if _file_id(current) != record["id"]:
        raise SyncRefusedError(f"migration file changed: {rel}")
    blob = current.read_bytes()
    digest = hashlib.sha256(blob).hexdigest()
    if (restore or "sha256" in record) and digest != record.get("sha256"):
        raise SyncRefusedError(f"migration checksum mismatch: {rel}")
    return current, digest, len(blob)


def _migrate_file(repo_root, home, rel, record, restore, lines):
    if not rel.startswith(("logs/", "docs/specs/")):
        raise SyncRefusedError("invalid migration prefix")
    target = _migration_path(repo_root, rel)
    backup = _migration_path(home, rel)
    current, digest, size = _migration_snapshot(target, backup, rel, record, restore)
    if not restore:
        if target.exists():
            raise SyncRefusedError(f"writer recreated {rel}; retain both files")
        record["sha256"] = digest
        lines.append(f"untrack-migration saved {rel} bytes={size}")
    elif current == target:
        return False  # repeat after a successful rename
    elif target.exists():
        lines.append(f"untrack-migration kept-newer {rel}; reconcile saved copy before resuming")
        return False
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        backup.rename(target)
        lines.append(f"untrack-migration restored {rel} bytes={size}")
    return True


def _migrate(repo_root, default, restore):
    home = _migration_dir(repo_root)
    manifest = _migration_path(home, "manifest.json")
    if restore and not home.exists():
        return ["untrack-migration restored=0 (no snapshot)"]
    ok, head = _git_text(repo_root, ["rev-parse", "HEAD"])
    if not ok or not _is_sha(head):
        raise SyncRefusedError("cannot identify migration checkout")
    journal = _migration_journal(repo_root, default, home, manifest, head, restore)
    files, incoming = journal["files"], journal["incoming"]
    lines, count = [], 0
    for rel, record in files.items():
        if _migrate_file(repo_root, home, rel, record, restore, lines):
            count += 1
    if not restore:
        factory_config.save_json(manifest, journal)
    elif not any(_migration_path(home, rel).exists() for rel in files):
        journal["files"] = {}  # completed retries must not re-read a growing log
        factory_config.save_json(manifest, journal)
    action = "restored" if restore else "preserved"
    lines.append(f"untrack-migration {action}={count} incoming={incoming}")
    return lines


def head_branch(repo_root):
    """HEAD as a branch name, or detached:<sha> when symbolic-ref HEAD does not resolve."""
    ok, ref = _git_text(repo_root, ["symbolic-ref", "HEAD"])
    if ok and ref.startswith(HEADS_PREFIX):
        return ref[len(HEADS_PREFIX):]
    ok2, sha = _git_text(repo_root, ["rev-parse", "--short", "HEAD"])
    return f"detached:{sha}" if ok2 else "unknown"


def _dest_prefix(name, surface):
    """Which sync_surface entry a default-branch blob path belongs to."""
    for prefix, _dst in sorted(surface, key=lambda pair: -len(pair[0])):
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
        dirs[:] = [d for d in dirs if d not in JUNK_DIRS
                   and not runtime_surface.redirected(os.path.join(root, d))]
        for f in files:
            full = os.path.join(root, f)
            if runtime_surface.redirected(full) or not os.path.isfile(full):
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
    prefixes = [p for p, _ in (surface or DEFAULT_SURFACE)]
    ok, raw = _git(repo_root, ["--literal-pathspecs", "ls-files", "-z", "--"] + prefixes)
    if not ok:
        raise GitError(f"cannot list tracked files: git ls-files failed ({raw})")
    out = raw.decode("utf-8").strip("\0").split("\0") if raw else []
    # Junk never names a drift path, in either direction (same filter as default_files()).
    return [p for p in out if not any(part in JUNK_DIRS for part in p.split("/"))]


def _runtime_only(path, default_dirs):
    """Runtime content the repo never installed: byte-code caches, the runtime's own config,
    other skills' subdirectories (whatsapp-bridge/), hand-made files.

    Ownership, not noise (#27 §2): these are reported as USER-CONFIG and never written, never
    refused. A .py/.md in a directory the default branch actually has IS repo-owned drift.
    """
    if not path.endswith((".py", ".md")):
        return True
    d = os.path.dirname(path)
    return bool(d) and d not in default_dirs


def _canonical(path):
    return os.path.normcase(os.path.abspath(path))


def _inside(root, target):
    """True when target is root or a descendant of it, compared canonically."""
    try:
        root, target = _canonical(root), _canonical(target)
        return os.path.commonpath([root, target]) == root
    except ValueError:
        return False


def granted_runtime(paths):
    """Canonical runtime/ subtrees the APPROVED surface declares (#35 F3).

    The exception is bound to the approved source -> target mapping: only the definitions
    prefix `runtime/` and its exact `.env.example` template may land in
    runtime/software-factory/, and only through canonical containment. Any other prefix
    pointing there, and the generated marker redirected into that subtree, gets no grant and
    reports DESTINATION-PROTECTED. PROTECTED_DESTINATIONS stays its own safety boundary, and
    destination key names are never switched on.
    """
    home = paths["hermes_home"]
    exception = _canonical(os.path.join(home, *RUNTIME_EXCEPTION))
    granted = []
    for prefix, key in paths.get("surface") or []:
        if prefix not in ("runtime", ENV_TEMPLATE):
            continue
        dest = paths.get(key) or ""
        if not dest:
            continue
        try:
            c = _canonical(dest)
        except (OSError, ValueError):
            continue
        if _inside(exception, c):
            granted.append(c)
    return granted


def _truthy(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def worker_context(paths):
    """True when this process runs inside a stage worker's worktree (runs/wt-<key>, #35 F2).

    Two signals, because a worker can point FACTORY_REPO at the control-plane checkout while
    executing its own copy under runs/: the script's derived repo root and the current
    directory. Either one under repo_root/runs means a detached stage worker.
    """
    runs = _canonical(paths.get("runs") or os.path.join(paths["repo_root"], "runs"))
    for probe in (_canonical(_derived_repo_root()), _canonical(os.getcwd())):
        if probe == runs or _inside(runs, probe):
            return True
    return False


def authority(paths):
    """orchestrator | audit | worker | unprivileged. Fail closed (#35 F2).

    Only the orchestrator may install bytes or ping the owner. Only the orchestrator and the
    daily audit may read the two live stores; every other context reads nothing there. The
    markers are environment, not config, so a worker running in its own worktree stays a
    worker even with FACTORY_ORCHESTRATOR set.
    """
    if worker_context(paths):
        return "worker"
    if _truthy("FACTORY_ORCHESTRATOR"):
        return "orchestrator"
    if _truthy("FACTORY_AUDIT"):
        return "audit"
    return "unprivileged"


def _unsafe_component(part):
    is_reserved = getattr(os.path, "isreserved", None)
    return (part == ".env" or part.endswith((" ", ".")) or ":" in part or
            (is_reserved is not None and is_reserved(part)))


def _safe_components(root, parts, target, is_file):
    current = root
    for part in parts:
        if _unsafe_component(part):
            return False
        current = os.path.join(current, part)
        if runtime_surface.redirected(current):
            return False
        expected_type = os.path.isfile if current == target and is_file else os.path.isdir
        if os.path.lexists(current) and not expected_type(current):
            return False
    return True


def _permitted_destination(parts, target, is_file, granted):
    if parts[0] in PROTECTED_DESTINATIONS:
        # runtime/ is reachable only through a declared mapping into runtime/software-factory.
        if parts[:2] != RUNTIME_EXCEPTION or not any(
                g == target or _inside(g, target) for g in granted):
            return False
    if is_file and parts == RUNTIME_EXCEPTION:
        return False
    return True


def _allowed(home, path, is_file, granted=()):
    """Validate every component before descending. Never follow a redirected destination."""
    if not os.path.isabs(path) or ".." in path.replace("\\", "/").split("/"):
        return False
    try:
        root, target = _canonical(home), _canonical(path)
        if target == root or os.path.commonpath([root, target]) != root:
            return False
        parts = tuple(os.path.relpath(target, root).split(os.sep))
        if not _permitted_destination(parts, target, is_file, granted):
            return False
        if runtime_surface.redirected(root):
            return False
        if not _safe_components(root, parts, target, is_file):
            return False
        # Also exclude alternate spellings such as Windows short-name aliases.
        return _canonical(os.path.realpath(target)) == os.path.join(
            _canonical(os.path.realpath(root)), *parts)
    except (OSError, ValueError):
        return False


def _directory_collisions(files, roots, protected):
    for path in files.keys() | roots.keys():
        parent = path if path in roots else os.path.dirname(path)
        while parent != os.path.dirname(parent):
            if parent in files:
                protected.add(f"DESTINATION-PROTECTED {files[parent][0]} {parent} (directory collision)")
                break
            parent = os.path.dirname(parent)


def _install_plan(paths, names):
    """One final-path index for exact files, directory contents and the generated marker.

    Include tracked, not-yet-merged names for ownership checks, NOT for copying. Directory
    roots may coincide, but two blobs may never claim one path or a parent of another blob.
    """
    home = paths["hermes_home"]
    granted = granted_runtime(paths)
    files, roots, protected, blocked = {}, {}, set(), set()

    def register(prefix, path, source=None):
        key = _canonical(path)
        if not _allowed(home, path, source is not None, granted):
            protected.add(f"DESTINATION-PROTECTED {prefix} {path}")
            blocked.add(key)
        elif source is None:
            roots.setdefault(key, []).append(prefix)
        elif key in files:
            protected.add(f"DESTINATION-PROTECTED {prefix} {path} (also {files[key][0]})")
            blocked.add(key)
        else:
            files[key] = (source, path)  # preserve original case for the actual copy

    # The generated marker is not declared repo content: its root must sit outside the
    # protected tree entirely, so a redirected runtime_scripts reports and copies nothing (#35 F3).
    if not _allowed(home, paths["runtime_scripts"], False):
        protected.add(f"DESTINATION-PROTECTED marker {paths['runtime_scripts']}")
        blocked.add(_canonical(paths["runtime_scripts"]))
    else:
        register("marker", os.path.join(paths["runtime_scripts"], factory_config.MARKER_NAME),
                 factory_config.MARKER_NAME)
    for prefix, root in paths["destinations"].items():
        if prefix not in names:
            register(prefix, root)
    for name in sorted(names):
        prefix = _dest_prefix(name, paths["surface"])
        path = paths["destinations"][prefix]
        if name != prefix:
            path = os.path.join(path, name[len(prefix) + 1:])
        register(prefix, path, name)
    _directory_collisions(files, roots, protected)
    return files, roots, sorted(protected), blocked


def _safe(mapping, blocked):
    """Only the paths that passed validation (#35 F5): one unsafe mapping must not hide the
    ownership and byte diagnostics of unrelated destinations."""
    return {key: value for key, value in mapping.items() if key not in blocked}


def _ownership(files, roots, merged):
    """Classify each installed path once, including exact files inside a mapped directory."""
    stray = {name for name, path in files.values() if name not in merged
             and name != factory_config.MARKER_NAME and os.path.isfile(path)}
    user, seen = {}, set(files)
    default_dirs = {os.path.dirname(n).replace("\\", "/") for n in merged}
    legacy = dict(DEFAULT_SURFACE)
    for root in sorted(roots, key=len, reverse=True):
        for rel in _walk_paths(root):
            full = _canonical(os.path.join(root, rel))
            if full in seen:
                continue
            seen.add(full)
            # Keep the legacy script/skill rule (#27). New surfaces own exact names only.
            old = [f"{p}/{rel}" for p in roots[root] if p in legacy]
            owned = next((p for p in old if not _runtime_only(p, default_dirs)), None)
            if owned:
                stray.add(owned)
            else:
                user[f"{roots[root][0]}/{rel}"] = full
    return sorted(stray), user


def _blob(repo, sha, name):
    ok, blob = _git(repo, ["show", f"{sha}:{name}"])
    if not ok:
        raise GitError(f"git show {sha}:{name} failed ({blob})")
    return blob


def _validate_progress(paths):
    """The job log is outside the profile; don't allow append writes into live stores."""
    home = _canonical(os.path.realpath(paths["hermes_home"]))
    progress = _canonical(os.path.realpath(paths["progress"]))
    if (progress == home or progress.startswith(home + os.sep) or
            os.path.basename(progress) == ".env" or runtime_surface.redirected(paths["progress"])):
        raise SyncRefusedError(f"DESTINATION-PROTECTED progress {paths['progress']}")


def _yaml_value(lines, index):
    """An indented scalar is data, even when its parent isn't a known secret key."""
    def level(line):
        # A sequence can start at the same indent as its key.
        return len(line) - len(line.lstrip().removeprefix("- "))

    indent = level(lines[index])
    key = _YAML_KEY.match(lines[index].lstrip())
    for i in range(index - 1, -1, -1):
        if not indent:
            break
        parent = lines[i].lstrip()
        if not parent or parent.startswith("#") or level(lines[i]) >= indent:
            continue
        # A literal or folded block can itself contain key-looking text.
        indicator = r"\s*[|>][+0-9-]*\s*(?:#.*)?$"
        if re.match(indicator, parent.removeprefix("-")) or re.search(":" + indicator, parent):
            return True
        # A child key needs a mapping parent, not an already-started scalar.
        entry = _YAML_KEY.match(parent)
        if entry and (not key or parent[entry.end():].partition("#")[0].strip()):
            return True
        indent = level(lines[i])
    return False


def _drift_token(lines, index, name):
    """Look for a leading name, not a match inside a quoted string or assignment value."""
    # In a definition a bare word can be a scalar (even a top-level list item),
    # not a heading as in a skill. Only consider keys and comments there.
    line = lines[index].lstrip()
    if not line.startswith("#"):
        if name.endswith((".yaml", ".yml")) and not _YAML_KEY.match(line):
            return "unnamed"
        if name == ENV_TEMPLATE and not _ENV_KEY.match(line):
            return "unnamed"
    match = re.match(r"[ \t#*-]*([A-Za-z_][A-Za-z0-9_.:#-]{0,31})", lines[index])
    if not match:
        return "unnamed"
    # A compact key:value pair must not expose the value, even if it looks like a name.
    token = re.sub(r":.+", "", match[1])
    # A short, innocent-looking name can continue a multiline credential. Check it in
    # context, stopping before any assignment on this line so we can still name its key.
    prefix = "".join(lines[:index]) + lines[index][:match.start(1)]
    if any(prefix.count(q) % 2 for q in ('"""', "'''")) or _yaml_value(lines, index):
        return "unnamed"
    if name == ENV_TEMPLATE:
        # The shared credential redactor recognizes shell names, not dotted dotenv keys.
        prefix = _ENV_KEY.sub("KEY=", prefix)
    if not log_enrich.strip_credentials(prefix + token).endswith(token):
        return "unnamed"
    return token if log_enrich.sanitize(token, 32) == token else "unnamed"


def _drift_detail(blob, installed, name=""):
    """Count runtime changes relative to the blob. An absent copy needs the entire blob."""
    before = blob.decode("utf-8", errors="replace").splitlines(keepends=True)
    if installed is None:
        before, after = [], before
    else:
        after = installed.decode("utf-8", errors="replace").splitlines(keepends=True)
    added = removed = 0
    token = None
    for op, i, end_i, j, end_j in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        added += end_j - j
        removed += end_i - i
        if token is None:
            token = _drift_token(after, j, name) if j < end_j else _drift_token(before, i, name)
    return added, removed, token or "unnamed"


def _sync_source(paths, check_only):
    """Report branch mismatches on audit, refuse them before an install."""
    repo_root = paths["repo_root"]
    # Which branch is canonical is origin's own answer, never the checkout or its config (#35 F1).
    remote_branch, remote_sha = remote_head(repo_root)
    cfg_default = str(paths["default_branch"] or "")
    branch = resolve_default_branch(repo_root, cfg_default)
    # Display keeps the origin/ spelling every report has always used; the remote lookups
    # below take the bare branch, never a local or tracking ref.
    default = f"origin/{branch}" if remote_branch else branch
    head = head_branch(repo_root)
    refused = _bare(head) != _bare(default)
    if refused and not check_only:
        raise SyncRefusedError(f"HEAD is on {head}, not {default}; refusing to sync")
    unverifiable = not remote_branch
    conflict = bool(remote_branch) and bool(cfg_default) and _bare(cfg_default) != _bare(remote_branch)
    if (unverifiable or conflict) and not check_only:
        raise SyncRefusedError(
            f"default branch unverifiable: origin HEAD reports "
            f"{remote_branch or 'no resolvable branch'}, config declares "
            f"{cfg_default or 'nothing'}; refusing to sync (#35 F1)")
    local_ref = not remote_backed(repo_root, branch)
    if local_ref and not check_only:
        raise SyncRefusedError(f"{branch} has no remote counterpart; refusing to sync")

    return branch, {"default": default, "head": head,
                    "refused": refused, "local_ref": local_ref,
                    "remote_branch": remote_branch, "remote_sha": remote_sha,
                    "cfg_default": cfg_default, "unverifiable": unverifiable, "conflict": conflict}


def _sync_commit(repo_root, branch, source, check_only):
    default = source["default"]
    # Pin the LIVE remote commit for inventory, blobs, declarations, marker and assertions,
    # then require its objects to be readable locally (#35 F1/F4). A topic branch naming
    # itself never reaches this point: the default came from origin HEAD.
    sha = remote_commit(repo_root, branch) or source["remote_sha"]
    if not _is_sha(sha):
        raise GitError(f"cannot resolve {branch} on origin: git ls-remote reported no commit")
    if not commit_present(repo_root, sha):
        refresh_remote(repo_root, branch)
    stale_source = not commit_present(repo_root, sha)
    if stale_source and not check_only:
        raise SyncRefusedError(f"remote commit {sha} of {default} is not present locally; run "
                               "git fetch origin before syncing (#35 F4)")
    ok_head, head_sha = _git_text(repo_root, ["rev-parse", "HEAD"])
    # A checkout behind or ahead of origin's default is reported, never a silent install: the
    # bytes always come from the pinned remote commit, so --check names the divergence and the
    # orchestrator fetches + --ff-only before syncing (#35 F4).
    stale_head = bool(ok_head and _is_sha(head_sha) and head_sha != sha)
    return {"sha": sha, "stale_source": stale_source, "stale_head": stale_head, "head_sha": head_sha}


def _sync_inventory(paths, sha, check_only):
    repo_root = paths["repo_root"]
    surface = paths["surface"]
    names = set(default_files(repo_root, sha, surface))
    missing = set(_tracked_paths(repo_root, surface)) - names
    empty = sorted(p for p, _ in surface if not any(n == p or n.startswith(p + "/") for n in names))
    files, roots, protected, blocked = _install_plan(paths, names | missing)
    if protected and not check_only:
        raise SyncRefusedError("; ".join(protected))
    # Install refuses globally on any unsafe mapping; --check still audits the paths that
    # validated, without traversing an unsafe root (#35 F5).
    files = _safe(files, blocked)
    stray, user = _ownership(files, _safe(roots, blocked), names)
    if not check_only and (missing or stray):
        detail = [f"MISSING-IN-DEFAULT {p}" for p in sorted(missing)]
        detail.extend(f"STRAY-RUNTIME {p}" for p in stray)
        raise SyncRefusedError("unmerged content, nothing copied: " + " ".join(detail))

    diagnostics = {"missing_in_default": sorted(missing), "stray_runtime": stray,
                   "user_config": _user_groups(user, surface), "user_paths": user,
                   "protected": protected, "empty": empty}
    return files, names, blocked, diagnostics


def _sync_assertions(paths, sha, names, role):
    repo_root = paths["repo_root"]
    # An assertion may be declared before its install source exists. Only merged
    # definition bytes count, even if the installed file and working tree agree.
    artifacts = {a for a, _ in paths["assert_surface"]}
    available = names
    if artifacts - names:
        available = names | set(default_files(repo_root, sha, paths["assert_surface"]))
    definitions = {a: _blob(repo_root, sha, a) for a in sorted(artifacts & available)}
    # Live stores are read only by the orchestrator and the daily audit; a stage worker or an
    # unmarked caller reads nothing there, and the skip is visible instead of silent (#35 F2).
    assertions = (runtime_surface.audit(paths, definitions) if role in ("orchestrator", "audit")
                  else [f"AUDIT-SKIPPED {a}" for a in sorted(artifacts)])
    return definitions, assertions


def _sync_files(repo_root, sha, files, names, definitions, check_only):
    drift_details = {}
    for name, dst in sorted(files.values()):
        if name not in names:
            continue
        blob = definitions[name] if name in definitions else _blob(repo_root, sha, name)
        installed = None
        if os.path.isfile(dst):
            with open(dst, "rb") as fh:
                installed = fh.read()
            if installed == blob:
                continue
        drift_details[name] = _drift_detail(blob, installed, name)
        if not check_only:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as fh:
                fh.write(blob)
    return drift_details


def sync(check_only=False):
    """Preflight the whole install, then compare and repair from a single remote commit."""
    _, local = factory_config.find_config(__file__)
    paths = resolve_locations(local)
    repo_root = paths["repo_root"]
    role = authority(paths)
    if not check_only and role != "orchestrator":
        raise SyncRefusedError(f"install requires the orchestrator context (role={role}); run "
                               "FACTORY_ORCHESTRATOR=1 python scripts/sync-runtime.py from the "
                               "control-plane checkout. Stage workers never install (#35 F2)")
    branch, source = _sync_source(paths, check_only)
    source.update(_sync_commit(repo_root, branch, source, check_only))
    sha = source["sha"]
    config_blob = _blob(repo_root, sha, "config.yaml")
    merged = factory_config.parse_config_text(config_blob.decode("utf-8"))
    if not factory_config.is_factory_config(merged):
        raise SyncRefusedError("default branch has no factory config")
    approved = resolve_locations(merged)
    if not check_only:
        for key in ("sync_surface", "assert_surface", "paths", "local_root", "default_branch"):
            if local.get(key) != merged.get(key):
                raise SyncRefusedError(f"unmerged {key} declaration; nothing copied")
        paths = approved
        _validate_progress(paths)

    files, names, blocked, diagnostics = _sync_inventory(paths, sha, check_only)
    definitions, assertions = _sync_assertions(paths, sha, names, role)
    drift_details = _sync_files(repo_root, sha, files, names, definitions, check_only)
    marker = None
    if _canonical(os.path.join(paths["runtime_scripts"], factory_config.MARKER_NAME)) not in blocked:
        marker = _sync_marker(config_blob, paths["runtime_scripts"], check_only)
    return {**source, **diagnostics, "role": role, "assertions": assertions, "marker": marker,
            "changed": list(drift_details), "drift_details": drift_details,
            "surface": paths["surface"], "destinations": paths["destinations"],
            "progress": approved["progress"], "hermes_home": approved["hermes_home"]}


def _sync_marker(blob, runtime_scripts, check_only=False):
    """Marker state vs the merged blob: copied | unchanged | drift | missing | failed: <msg>."""
    marker_path = os.path.join(runtime_scripts, factory_config.MARKER_NAME)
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


def _runtime_file(full):
    """Runtime bytes behind a repo-relative surface path, as a size summary only: a drift
    report must not dump the owner's file content into an issue comment or the job log."""
    if not full or not os.path.isfile(full):
        return "absent from runtime"
    try:
        return f"present ({os.path.getsize(full)} bytes)"
    except OSError as e:
        return f"present (unreadable: {type(e).__name__})"


def _user_groups(paths, surface):
    """Group a runtime-only subtree once. Loose files in a shared install directory stand alone."""
    groups = {}
    for path in sorted(paths):
        prefix = _dest_prefix(path, surface)
        root = prefix + "/" + path[len(prefix) + 1:].split("/", 1)[0]
        groups.setdefault(root, []).append(path)
    return groups


def _user_label(root, paths):
    if len(paths) == 1:
        return paths[0]
    return f"{root} files={len(paths)} example={paths[0]}"


def _decisions(result):
    """One safe summary per user subtree or assertion. Never include live values."""
    states = {}
    for root, paths in result["user_config"].items():
        live = (_runtime_file(result["user_paths"][paths[0]]) if len(paths) == 1
                else f"present ({len(paths)} files)")
        states[root] = (f"absent from {result['default']}", live)
    for line in result["assertions"]:
        code, path = line.split()[:2]
        repo = "absent from" if code == "ASSERT-MISSING" else "declared in"
        states[path] = (f"{repo} {result['default']}", code)
    return states


def ping_report(item, result):
    """Owner-facing drift report (#27 §3): one line per user subtree or assertion.

    Sorted by path, no timestamps, and the last line is the bot marker — comments are posted
    with the owner's own token, so without the marker a comment quoting a gate phrase would
    read as the owner's approval.
    """
    states = _decisions(result)
    groups = result["user_config"]
    lines = [f"Runtime drift for {item}. Nothing was copied.", ""]
    for root, paths in groups.items():
        repo, live = states[root]
        lines.append(f"USER-CONFIG {_user_label(root, paths)} - repo: {repo}; runtime: {live}")
    if groups:
        lines.append("Optional per group: keep-runtime (leave it) or adopt-repo "
                     "(review a commit making the repo own it).")
    if result["assertions"]:
        lines.extend(["", "ASSERTION DRIFT"])
        for path in sorted(states.keys() - groups.keys()):
            repo, live = states[path]
            lines.append(f"{path} - repo: {repo}; runtime: {live}")
        lines.append("Decide per definition: adopt-live (review a sanitized repo change) "
                     "or change-runtime (owner changes the setting or job).")
    lines.append("<!-- factory-bot -->")
    return "\n".join(lines)


def log_drift(item, result, progress):
    """Keep all relative names on a single row so the daily report can list every file."""
    rows = []
    groups = result["user_config"]
    for path, (repo, live) in sorted(_decisions(result).items()):
        rows.append({"ts": datetime.now(timezone.utc).isoformat(), "kind": "drift",
                     "item": item, "file": path,
                     **({"user_paths": groups[path]} if path in groups else {}),
                     "repo_state": repo, "runtime_state": live,
                     "decision": "pending"})
    if rows:
        factory_config.append_progress(progress, "".join(json_line(row) for row in rows))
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


def _untrack(args):
    # One-time #45 rollout step (#21): move the control plane onto the local-only log and
    # specs without losing or blocking the live files. Orchestrator-only, like --ping: a
    # stage worker never rearranges the checkout it is not allowed to update.
    paths = resolve_locations()
    role = authority(paths)
    if role != "orchestrator" or _truthy("FACTORY_STAGE_WORKER"):
        raise SyncRefusedError(f"untrack migration requires the orchestrator context "
                               f"(role={role}); set FACTORY_ORCHESTRATOR=1 from the "
                               "control-plane checkout")
    if sorted(args) not in (["--preserve-untracked", "--writers-stopped"],
                            ["--restore-untracked", "--writers-stopped"]):
        raise SyncRefusedError("stop all legacy writers until restore; confirm with --writers-stopped")
    default = resolve_default_branch(paths["repo_root"], paths.get("default_branch"))
    lines = (preserve_untracked(paths["repo_root"], default) if "--preserve-untracked" in args
             else restore_untracked(paths["repo_root"], default))
    for line in lines:
        print(line)


def _ping(args, item, result):
    # Ping is orchestrator-only, preview included: a worker's report would land on the
    # item it is working as owner noise (#27 adversary F2, #35 F2).
    if result["role"] != "orchestrator":
        raise SyncRefusedError(f"--ping requires the orchestrator context "
                               f"(role={result['role']}); set FACTORY_ORCHESTRATOR=1 from "
                               "the control-plane checkout. Workers never ping, not even "
                               "with --dry-run (#35 F2)")
    groups = result["user_config"]
    dry = "--dry-run" in args
    if not groups and not result["assertions"]:
        print(f"drift-pinged item={item} user_config=0 comment=none")
        return
    body = ping_report(item, result)
    # A dry-run previews the report: it writes neither the comment nor the job log, so a
    # preview cannot append drift rows the owner was never shown and inflate the daily
    # review's pending_user_decisions (#29 review F1).
    if dry:
        print(body)
    else:
        _validate_progress(result)
        post_ping(item, body)
        log_drift(item, result, result["progress"])
    print(f"drift-pinged item={item} user_config={len(groups)}"
          + (" dry-run=yes drift_rows=0" if dry else ""))


def _print_source_details(result):
    if result["local_ref"]:
        print(f"LOCAL-REF {result['default']} has no remote counterpart: sync would refuse")
    if result["unverifiable"]:
        print("REMOTE-UNVERIFIED origin HEAD reports no resolvable default branch: sync would refuse")
    if result["conflict"]:
        print(f"DEFAULT-CONFLICT config default_branch {result['cfg_default']} != "
              f"origin {result['remote_branch']}")
    if result["stale_source"]:
        print(f"REMOTE-COMMIT-MISSING {result['sha']} of {result['default']} is not present "
              "locally: git fetch origin first")
    if result["stale_head"]:
        print(f"HEAD-STALE {result['head_sha']} != {result['default']} {result['sha']}")
    if result["refused"]:
        print(f"HEAD {result['head']} != {result['default']}")
    # Reports, never refusals: the marker is generated by sync, so drift here is diagnosable.
    if result["marker"] == "drift":
        print(f"MARKER-DRIFT {factory_config.MARKER_NAME} differs from "
              f"{result['default']}:config.yaml")
    elif result["marker"] == "missing":
        print(f"MARKER-MISSING {factory_config.MARKER_NAME} absent from runtime scripts")


def _print_check(args, result):
    if not result["protected"]:
        print("DRIFT " + (" ".join(result["changed"]) if result["changed"] else "none"))
    for name in result["changed"][:DRIFT_DETAIL_LIMIT]:
        added, removed, token = result["drift_details"][name]
        print(f"DRIFT-DETAIL {name} +{added}/-{removed} {token}")
    hidden = len(result["changed"]) - DRIFT_DETAIL_LIMIT
    if hidden > 0:
        print(f"DRIFT-DETAIL TRUNCATED hidden={hidden}")
    for line in result["protected"]:
        print(line)
    for prefix in result["empty"]:
        print(f"SURFACE-EMPTY {prefix}")
    for rel in result["missing_in_default"]:
        print(f"MISSING-IN-DEFAULT {rel}")
    for rel in result["stray_runtime"]:
        print(f"STRAY-RUNTIME {rel}")
    groups = result["user_config"]
    for root, paths in groups.items():
        print(f"USER-CONFIG {_user_label(root, paths)}")
    if groups and "--user-paths" in args:
        # Private child-process output for the daily audit. Never parse formatted labels.
        print("USER-PATHS " + json.dumps(groups, sort_keys=True))
    _print_source_details(result)
    for line in result["assertions"]:
        print(line)


def main():
    args = sys.argv[1:]
    if "--preserve-untracked" in args or "--restore-untracked" in args:
        return _untrack(args)
    check = "--check" in args or "--dry-run" in args or "--user-paths" in args
    item = _opt(args, "--ping")
    result = sync(check or item is not None)
    if item is not None:
        return _ping(args, item, result)
    if check:
        return _print_check(args, result)
    progress = result["progress"]
    for prefix in result["empty"]:
        print(f"SURFACE-EMPTY {prefix}")
    os.makedirs(os.path.dirname(progress), exist_ok=True)
    note = (f"copied {' '.join(result['changed'])} from {result['sha']}"
            if result["changed"] else f"unchanged from {result['sha']}")
    if result["marker"] not in ("unchanged", None):
        note = note + f"; marker {result['marker']}"
    factory_config.append_progress(progress, json_line({
        "ts": datetime.now(timezone.utc).isoformat(), "kind": "sync", "item": "runtime",
        "stage": "sync", "status": "ok", "note": note}))
    print("synced " + (" ".join(result["changed"]) if result["changed"] else
                       "nothing (runtime already matches the merged default branch)"))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                                   # noqa: BLE001
        print(f"SYNC-FAILED {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
