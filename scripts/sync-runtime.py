#!/usr/bin/env python3
"""Copy the repo's canonical files into the Hermes runtime.

The repo is the source of truth; Hermes executes from $HERMES_HOME/scripts and loads skills
from $HERMES_HOME/skills. Run this after merging a pull request that changed the factory,
and before trusting any behaviour claim.

  sync-runtime.py            # copy scripts + skill
  sync-runtime.py --check    # report drift without writing
"""
import os
import shutil
import sys
from datetime import datetime, timezone

REPO = os.environ.get("FACTORY_REPO", r"C:\github\software-factory")
HOME = os.environ.get("HERMES_HOME") or r"C:\Users\aethe\AppData\Local\hermes"
PROGRESS = os.path.join(REPO, "logs", "progress.jsonl")

MAP = [
    (os.path.join(REPO, "scripts"), os.path.join(HOME, "scripts")),
    (os.path.join(REPO, "skills", "software-factory"), os.path.join(HOME, "skills", "software-factory")),
]


def sync(check_only=False):
    changed, missing = [], []
    for src, dst in MAP:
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


def main():
    check = "--check" in sys.argv[1:]
    changed, missing = sync(check)
    if check:
        print("DRIFT " + (" ".join(changed) if changed else "none"))
        if missing:
            print("MISSING " + " ".join(missing))
        return
    if changed:
        with open(PROGRESS, "a", encoding="utf-8") as fh:
            fh.write(json_line({"ts": datetime.now(timezone.utc).isoformat(), "kind": "sync",
                                "item": "runtime", "stage": "sync", "status": "ok",
                                "note": "copied " + " ".join(changed)}))
    print("synced " + (" ".join(changed) if changed else "nothing (runtime already matches repo)"))


def json_line(d):
    import json
    return json.dumps(d, sort_keys=True) + "\n"


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                                   # noqa: BLE001
        print(f"SYNC-FAILED {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
