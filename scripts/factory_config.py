#!/usr/bin/env python3
"""Shared factory-config discovery for the four factory scripts.

Hyphenated module names (factory-scan.py, sync-runtime.py) are not importable, so each script
does:

    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import factory_config

and calls find_config(__file__). The scripts directory holds this module in both the repo copy
and the runtime copy.

Why this exists: every script derives its repo root from its own location, so a runtime copy
under $HERMES_HOME derives $HERMES_HOME and Hermes' OWN config.yaml parses fine there. Accepting
any existing file made Hermes' config win the candidate list: no owners -> zero watched repos,
empty gate maps, and state/logs written outside the control plane. One predicate decides
acceptance, in every module: a config must declare owners or gate_owner.

Stdlib only: yaml is not guaranteed in the interpreter that runs cron scripts.
"""
import base64
import hashlib
import json
import ntpath
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone

MARKER_NAME = "factory-config.yaml"
CONFIG_NAME = "config.yaml"

# Only these per-item Markdown files belong to _post_comment and daily cleanup.
COMMENT_SUFFIXES = ("merge-evidence", "forge-ping", "review-turns-ping")


def _acquire(lock, wait):
    if os.name == "nt":
        import msvcrt
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
        except PermissionError as exc:
            if wait:
                raise
            # The Windows CRT reports a conflicting non-blocking byte lock as EACCES.
            raise BlockingIOError("lock busy") from exc
    else:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))


def _acquire_until(lock, deadline):
    while True:
        try:
            _acquire(lock, False)
            return
        except OSError as exc:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.2, remaining))
                if time.monotonic() < deadline:
                    continue
            raise BlockingIOError(f"timed out waiting for {lock.name}") from exc


@contextmanager
def file_lock(path, *, wait=False, timeout=None):
    """Lock a stable sidecar. A timeout overrides wait and bounds non-blocking retries."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a+b") as lock:
        lock.seek(0)
        if timeout is None:
            _acquire(lock, wait)
        else:
            _acquire_until(lock, time.monotonic() + timeout)
        yield


def progress_time(event):
    """One clock for daily reporting and retention. Unknown dates are not expired."""
    raw = event.get("ts") if isinstance(event, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
        return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def worker_login(cfg):
    """The account that posts factory artifacts, independent of operator membership."""
    return cfg.get("worker_login", cfg.get("gate_owner", "aethen22"))


def ci_workflow_pin(cfg, repo):
    """Only the control plane can enroll a repository or approve a new quality workflow."""
    repos = cfg.get("ci_repositories", {})
    if not isinstance(repos, dict):
        raise ValueError("ci_repositories must map owner/repo to a workflow SHA256")
    pins = [pin for name, pin in repos.items() if name.casefold() == repo.casefold()]
    if not pins:
        return None
    if len(pins) != 1 or not isinstance(pins[0], str) or not re.fullmatch("[0-9a-f]{64}", pins[0]):
        raise ValueError("invalid or ambiguous workflow SHA256 in ci_repositories")
    return pins[0]


def verify_ci_workflow(content, pin):
    """Check GitHub's Contents response for the raw workflow bytes at the PR head."""
    if (not isinstance(content, dict) or content.get("type") != "file"
            or content.get("path") != ".github/workflows/quality.yml"
            or content.get("encoding") != "base64" or not isinstance(content.get("content"), str)):
        raise ValueError("unreadable CI workflow")
    raw = base64.b64decode(content["content"].replace("\n", ""), validate=True)
    if hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError("unapproved CI workflow")


def valid_duration(value):
    """Validate self-reported elapsed seconds, never a worker's runtime."""
    try:
        return not isinstance(value, bool) and 0 <= float(value) <= 86400
    except (TypeError, ValueError, OverflowError):
        return False


def append_progress(path, text):
    # Open only after acquiring the lock: even an appender queued during rotation
    # must write to the replacement, not to an unlinked old inode.
    with file_lock(os.fspath(path) + ".lock", wait=True), open(path, "a", encoding="utf-8") as fh:
        fh.write(text)


@contextmanager
def atomic_writer(path):
    directory = os.path.dirname(os.path.abspath(path))
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                     suffix=".tmp", delete=False) as fh:
        try:
            yield fh
            fh.close()  # required before replace on Windows
            os.replace(fh.name, path)
        finally:
            fh.close()
            if os.path.exists(fh.name):
                os.unlink(fh.name)


def save_json(path, data):
    with atomic_writer(path) as fh:
        json.dump(data, fh, indent=2)

# Fallback sync surface (#27 §1) for a config that declares no sync_surface: the two prefixes
# the factory has always installed, so existing installs keep working and --check output stays
# comparable. One definition, shared by sync-runtime.py, so no module hardcodes its own list.
DEFAULT_SYNC_SURFACE = [("scripts", "runtime_scripts"),
                        ("skills/software-factory", "skill_dir")]


def sync_surface(cfg):
    """Repo prefix -> runtime destination key, from config.yaml sync_surface; sorted by prefix.

    Optional: missing/empty returns DEFAULT_SYNC_SURFACE. A new routine dir is installed by
    declaring it here (plus a paths: destination if it needs one), never by editing code.
    Sorted output keeps every report line byte-stable across ticks.
    """
    block = cfg.get("sync_surface") if isinstance(cfg, dict) else None
    if not isinstance(block, dict) or not block:
        return sorted(DEFAULT_SYNC_SURFACE)
    return sorted((str(k), str(v)) for k, v in block.items())


def assert_surface(cfg):
    """Optional extra comparisons for installed definitions, never write grants."""
    block = cfg.get("assert_surface") if isinstance(cfg, dict) else None
    return sorted((str(k), str(v)) for k, v in block.items()) if isinstance(block, dict) else []


def script_dir(script_file=None):
    """The directory this module (or the calling script) lives in."""
    return os.path.dirname(os.path.realpath(script_file or __file__))


def derived_repo_root(script_file=None):
    """Repo root from where the script lives: dirname(dirname(realpath(script_file)))."""
    return os.path.dirname(os.path.dirname(os.path.realpath(script_file or __file__)))


def default_hermes_home():
    home = os.environ.get("HERMES_HOME")
    if home:
        return home
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return os.path.join(local_appdata, "hermes")
    return os.path.join(os.path.expanduser("~"), ".local", "share", "hermes")


def directory_path(value):
    """Trim directory separators without resolving '..' or turning C:/ into drive-relative C:."""
    drive, tail = ntpath.splitdrive(str(value))
    return drive + (tail.rstrip("/\\") or tail[:1])


def location_path(key, value):
    """Normalize factory directories only. A custom sync destination can be a file."""
    if key in ("repo_root", "hermes_home", "state", "runs", "runtime_scripts", "factory_runtime",
               "skill_dir") or key.endswith("_skill_dir"):
        return directory_path(value)
    return value


def _expand(value, resolved):
    """Fill {key} placeholders from already-resolved keys; an unknown placeholder is an error."""
    out = str(value)
    for _ in range(3):
        if "{" not in out:
            break
        for key, val in resolved.items():
            token, path = "{" + key + "}", str(val)
            # A filesystem root already supplies the separator for a child path.
            if path.endswith(("/", "\\")):
                out = out.replace(token + "/", path).replace(token + "\\", path)
            out = out.replace(token, path)
    if "{" in out:
        raise ValueError(f"unresolved placeholder in config paths: {out}")
    return out


def parse_config(path):
    with open(path, encoding="utf-8") as fh:
        return parse_config_text(fh.read())


def _scalar(value):
    # Flow lists deliberately stay strings: the scan's _keep_labels splits them.
    if value.startswith(("'", '"')):
        end = value.rfind(value[0])
        if end == 0:
            raise ValueError("unterminated quoted scalar")
        return value[1:end]
    value = value.partition(" #")[0].rstrip()
    if value.startswith("[") and not value.endswith("]"):
        raise ValueError("unterminated flow value")
    return int(value) if value.isdigit() else value


def _literal_block(lines, i, indent, strip_newline):
    block = []
    margin = None
    while i < len(lines):
        raw = lines[i]
        if raw.strip():
            depth = len(raw) - len(raw.lstrip())
            if depth <= indent:
                break
            margin = margin or depth
        block.append(raw[margin:] if raw.strip() else "")
        i += 1
    return "\n".join(block).rstrip("\n") + ("" if strip_newline else "\n"), i


def _mapping_value(key, value):
    if not value or value.startswith("#"):
        return None
    try:
        return _scalar(value)
    except ValueError as exc:
        raise ValueError(f"{key}: {exc}") from exc


def _sequence_scalar(item):
    return item.startswith(("'", '"')) or (": " not in item and not item.endswith(":"))


def _config_tokens(lines):
    """Preserve comments and blank lines inside literal blocks."""
    tokens = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        body = line.strip()
        if not body or body.startswith("#") or body in ("---", "..."):
            continue
        indent = len(line) - len(line.lstrip())
        if body.startswith("- "):
            item = body[2:].strip()
            if _sequence_scalar(item):
                tokens.append((indent, None, _scalar(item)))
                continue
            tokens.append((indent, None, None))
            indent += 2
            body = item
        key, sep, value = body.partition(":")
        if not sep or not key:
            raise ValueError("expected a mapping entry")
        value = value.strip()
        if value.partition(" #")[0].rstrip() in ("|", "|-"):
            value, i = _literal_block(lines, i, indent, value.startswith("|-"))
        else:
            value = _mapping_value(key, value)
        tokens.append((indent, key.strip(), value))
    return tokens


def _child_container(tokens, i, indent, key):
    if key is not None and i + 1 < len(tokens):
        depth, next_key, _ = tokens[i + 1]
        if next_key is None and depth >= indent:
            # Keep an indentless sequence on the stack for its same-depth items.
            return indent - int(depth == indent), []
    return indent, {}


def parse_config_text(text):
    """Read the factory YAML subset, including indented and indentless sequences."""
    tokens = _config_tokens(text.splitlines())
    root = {}
    stack = [(-1, root)]
    for i, (indent, key, value) in enumerate(tokens):
        while indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if isinstance(parent, list) and key is not None:
            # End of an indentless sequence at the same level as its key.
            stack.pop()
            parent = stack[-1][1]
        if value is None:
            depth, value = _child_container(tokens, i, indent, key)
            stack.append((depth, value))
        if key is None:
            if not isinstance(parent, list):
                raise ValueError("unexpected sequence entry")
            parent.append(value)
        else:
            parent[key] = value
    return root


def is_factory_config(cfg):
    """A parsed mapping is the factory control plane only if it declares owners or gate_owner."""
    return isinstance(cfg, dict) and ("owners" in cfg or "gate_owner" in cfg)


def _config_candidates(script_file, env_cfg):
    env_repo = os.environ.get("FACTORY_REPO")
    if env_cfg:
        yield env_cfg
    if env_repo:
        yield os.path.join(env_repo, CONFIG_NAME)
    yield os.path.join(script_dir(script_file), MARKER_NAME)
    yield os.path.join(derived_repo_root(script_file), CONFIG_NAME)


def find_config(script_file=None):
    """Candidates in precedence order -> (path, cfg). Never fatal on a broken candidate.

    Order: FACTORY_CONFIG env -> FACTORY_REPO/config.yaml -> <script dir>/factory-config.yaml
    (the runtime marker sync-runtime.py generates) -> <derived repo root>/config.yaml.
    A candidate that exists but fails the predicate is rejected and the search continues; one
    that exists but cannot be read is rejected too and recorded as "(unreadable: <type>)".
    FACTORY_CONFIG is an explicit operator override: pointing it at a non-factory config raises
    naming that path instead of falling through, so a mistake cannot re-create the defect.
    Nothing qualifies -> FileNotFoundError naming every path tried, in order, with reasons.
    """
    env_cfg = os.environ.get("FACTORY_CONFIG")
    tried = []
    for cand in dict.fromkeys(_config_candidates(script_file, env_cfg)):
        if not os.path.isfile(cand):
            tried.append(cand)
            continue
        try:
            cfg = parse_config(cand)
        except (OSError, ValueError) as e:
            tried.append(f"{cand} (unreadable: {type(e).__name__})")
            if cand == env_cfg:
                raise FileNotFoundError(f"factory config not found: {cand} (unreadable: "
                                        f"{type(e).__name__})") from e
            continue
        if is_factory_config(cfg):
            return cand, cfg
        if cand == env_cfg:
            raise FileNotFoundError(f"factory config not found: FACTORY_CONFIG override "
                                    f"{cand} declares neither owners nor gate_owner")
        tried.append(f"{cand} (not a factory config: no owners/gate_owner)")
    raise FileNotFoundError("factory config not found: " + "; ".join(tried))


def progress_path(script_file):
    """Resolve the same local log for the stage writer and the daily reader."""
    _, resolved = resolved_paths(script_file)
    return (os.environ.get("FACTORY_PROGRESS") or _expand(resolved["paths"].get("progress") or "", resolved)
            or os.path.join(resolved["repo_root"], "logs", "progress.jsonl"))


def resolved_paths(script_file=None):
    """The control plane roots every artifact writer shares: repo, runs, state, config.

    Precedence matches progress_path: env override -> config paths -> location derived from
    the script. Stage reports belong to the control plane's runs directory, never a worker's
    worktree, so cleanup ownership stays single-sourced (#53 review F19).
    """
    _, cfg = find_config(script_file)
    paths = cfg.get("paths") or {}
    if not isinstance(paths, dict):
        paths = {}
    derived = derived_repo_root(script_file)
    resolved = {"local_root": directory_path(cfg.get("local_root") or derived), "paths": paths}
    root = os.environ.get("FACTORY_REPO") or _expand(paths.get("repo_root") or "", resolved) or derived
    resolved["repo_root"] = directory_path(root)
    resolved["config"] = (os.environ.get("FACTORY_CONFIG") or _expand(paths.get("config") or "", resolved)
                          or os.path.join(resolved["repo_root"], CONFIG_NAME))
    return cfg, resolved


def report_root(script_file, resolved):
    """The directory that owns runs/ and state/ on THIS host.

    A GitHub Actions runner inherits the Windows repo_root from config.yaml and never sets
    FACTORY_REPO, so the expanded path is a literal drive directory that does not exist there;
    mkdir would then plant a stray tree inside the checkout. Fall back to the checkout the
    script lives in. An explicit FACTORY_REPO or env override stays authoritative, and a real
    control-plane root is never replaced (#53 REPORTPATH53).
    """
    root = resolved["repo_root"]
    if os.environ.get("FACTORY_REPO") or os.path.isdir(root):
        return root
    return directory_path(derived_repo_root(script_file))


def _child_path(script_file, resolved, env_key, config_key):
    env = os.environ.get(env_key)
    if env:
        return directory_path(env)
    root = report_root(script_file, resolved)
    configured = resolved["paths"].get(config_key)
    if configured:
        return directory_path(_expand(configured, {**resolved, "repo_root": root}))
    return directory_path(os.path.join(root, config_key))


def runs_path(script_file):
    """Where machine reports live: {repo_root}/runs unless config or env says otherwise."""
    _, resolved = resolved_paths(script_file)
    return _child_path(script_file, resolved, "FACTORY_RUNS", "runs")


def state_path(script_file):
    """Where the tool inventory lives: {repo_root}/state unless config or env says otherwise.

    Never the caller's cwd: an inventory run from a worker worktree or a runtime copy would
    leave an unowned state/toolset.json that hygiene never purges (#53 TOOLSTATE53).
    """
    _, resolved = resolved_paths(script_file)
    return _child_path(script_file, resolved, "FACTORY_STATE", "state")
