#!/usr/bin/env python3
"""Copy the repo's canonical files into the Hermes runtime.

The repo is the source of truth; Hermes executes from the resolved runtime scripts directory
and loads skills from $HERMES_HOME/skills. Run this after merging a pull request that changed
the factory, and before trusting any behaviour claim.

  sync-runtime.py            # copy scripts + skill
  sync-runtime.py --check    # report drift without writing

Location precedence: FACTORY_REPO / HERMES_HOME env -> config.yaml paths: -> derived from
this script's own directory. No machine path in source; a missing config fails naming the
paths tried. Sync semantics (byte comparison, per-file copy) are unchanged.
"""
import json
import os
import shutil
import sys
from datetime import datetime, timezone


def _derived_repo_root():
    """Repo root from where this script lives: dirname(dirname(realpath(__file__)))."""
    return os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def _default_hermes_home():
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
    """Stdlib-only YAML subset: nested maps of scalars, comments ignored."""
    root = {}
    stack = [(-1, root)]
    for raw in open(path, encoding="utf-8"):
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        key, _, val = stripped.partition(":")
        val = val.strip()
        if " #" in val:
            val = val.split(" #", 1)[0].strip()
        cur = stack[-1][1]
        if val == "":
            child = {}
            cur[key] = child
            stack.append((indent, child))
        elif val[0] in "\"'":                  # quoted scalar: "" is a real empty string
            cur[key] = val.strip("\"'")
        elif val.isdigit():
            cur[key] = int(val)
        else:
            cur[key] = val.strip('"').strip("'")
    return root


def resolve_locations():
    """env -> config paths: -> derived. Returns repo root, hermes home, runtime scripts, progress."""
    derived_root = _derived_repo_root()
    candidates = []
    env_cfg = os.environ.get("FACTORY_CONFIG")
    if env_cfg:
        candidates.append(env_cfg)
    env_repo = os.environ.get("FACTORY_REPO")
    if env_repo:
        candidates.append(os.path.join(env_repo, "config.yaml"))
    candidates.append(os.path.join(derived_root, "config.yaml"))
    tried, cfg = [], None
    for cand in candidates:
        if cand in tried:
            continue
        tried.append(cand)
        if os.path.isfile(cand):
            cfg = parse_config(cand)
            break
    if cfg is None:
        raise FileNotFoundError("config not found: " + "; ".join(tried))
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
        "progress": pick("progress", os.path.join(repo_root, "logs", "progress.jsonl")),
    }


def sync(check_only=False):
    paths = resolve_locations()
    map_pairs = [
        (os.path.join(paths["repo_root"], "scripts"), paths["runtime_scripts"]),
        (os.path.join(paths["repo_root"], "skills", "software-factory"),
         os.path.join(paths["hermes_home"], "skills", "software-factory")),
    ]
    changed, missing = [], []
    for src, dst in map_pairs:
        if not os.path.isdir(src):
            missing.append(src)
            continue
        os.makedirs(dst, exist_ok=True)
        for name in sorted(os.listdir(src)):
            s, d = os.path.join(src, name), os.path.join(dst, name)
            if not os.path.isfile(s):
                continue
            needs = True
            if os.path.exists(d):
                src_bytes, dst_bytes = open(s, "rb").read(), open(d, "rb").read()
                needs = src_bytes != dst_bytes
            else:
                missing.append(d)
            if needs:
                changed.append(name)
                if not check_only:
                    shutil.copy2(s, d)
    return changed, missing


def json_line(d):
    return json.dumps(d, sort_keys=True) + "\n"


def main():
    check = "--check" in sys.argv[1:]
    changed, missing = sync(check)
    if check:
        print("DRIFT " + (" ".join(changed) if changed else "none"))
        if missing:
            print("MISSING " + " ".join(missing))
        return
    if changed:
        progress = resolve_locations()["progress"]
        os.makedirs(os.path.dirname(progress), exist_ok=True)
        with open(progress, "a", encoding="utf-8") as fh:
            fh.write(json_line({"ts": datetime.now(timezone.utc).isoformat(), "kind": "sync",
                                "item": "runtime", "stage": "sync", "status": "ok",
                                "note": "copied " + " ".join(changed)}))
    print("synced " + (" ".join(changed) if changed else "nothing (runtime already matches repo)"))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                                   # noqa: BLE001
        print(f"SYNC-FAILED {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
