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
import os

MARKER_NAME = "factory-config.yaml"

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


def _expand(value, resolved):
    """Fill {key} placeholders from already-resolved keys; an unknown placeholder is an error."""
    out = str(value)
    for _ in range(3):
        if "{" not in out:
            break
        for key, val in resolved.items():
            out = out.replace("{" + key + "}", str(val))
    if "{" in out:
        raise ValueError(f"unresolved placeholder in config paths: {out}")
    return out


def parse_config(path):
    """Stdlib-only YAML subset: nested maps of scalars, comments ignored.
    yaml is not guaranteed in the interpreter that runs cron scripts, so no imports."""
    root = {}
    stack = [(-1, root)]                     # (indent of keys living in this dict, dict)
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.rstrip()
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(line) - len(line.lstrip())
            while len(stack) > 1 and indent <= stack[-1][0]:
                stack.pop()
            key, _, val = stripped.partition(":")
            val = val.strip()
            if " #" in val:                   # drop trailing inline comment
                val = val.split(" #", 1)[0].strip()
            cur = stack[-1][1]
            if val == "":
                child = {}
                cur[key] = child
                stack.append((indent, child))
            elif val[0] in "\"'":              # quoted scalar: "" is a real empty string
                cur[key] = val.strip("\"'")
            elif val.isdigit():
                cur[key] = int(val)
            else:
                cur[key] = val.strip('"').strip("'")
    return root


def is_factory_config(cfg):
    """A parsed mapping is the factory control plane only if it declares owners or gate_owner."""
    return isinstance(cfg, dict) and ("owners" in cfg or "gate_owner" in cfg)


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
    sdir = script_dir(script_file)
    derived = derived_repo_root(script_file)
    env_cfg = os.environ.get("FACTORY_CONFIG")
    env_repo = os.environ.get("FACTORY_REPO")
    candidates = []
    if env_cfg:
        candidates.append(env_cfg)
    if env_repo:
        candidates.append(os.path.join(env_repo, "config.yaml"))
    candidates.append(os.path.join(sdir, MARKER_NAME))
    candidates.append(os.path.join(derived, "config.yaml"))
    seen, tried = [], []
    for cand in candidates:
        if cand in seen:
            continue
        seen.append(cand)
        if not os.path.isfile(cand):
            tried.append(cand)
            continue
        try:
            cfg = parse_config(cand)
        except (UnicodeDecodeError, OSError, ValueError) as e:   # noqa: BLE001
            tried.append(f"{cand} (unreadable: {type(e).__name__})")
            if cand == env_cfg:
                raise FileNotFoundError(f"factory config not found: {cand} (unreadable: "
                                        f"{type(e).__name__})") from e
            continue
        tried.append(f"{cand} (not a factory config: no owners/gate_owner)")
        if cand == env_cfg and not is_factory_config(cfg):
            raise FileNotFoundError(f"factory config not found: FACTORY_CONFIG override "
                                    f"{cand} declares neither owners nor gate_owner")
        if is_factory_config(cfg):
            return cand, cfg
    raise FileNotFoundError("factory config not found: " + "; ".join(tried))
