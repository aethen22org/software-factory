#!/usr/bin/env python3
"""Generate or check the factory quality caller in an operator-selected checkout."""
import argparse
import hashlib
import re
import sys
from pathlib import Path

import factory_config
from runtime_surface import redirected

WORKFLOW = Path(".github/workflows/quality.yml")
CALLER = """# Managed by software-factory/scripts/quality_workflow.py
name: Software Factory quality
on:
  pull_request:
    branches: [{base}]
permissions:
  contents: read
jobs:
  quality:
    if: github.event.pull_request.head.repo.full_name == github.repository
    uses: aethen22org/software-factory/.github/workflows/shared-quality.yml@{pin}
"""


def render(pin, base="main"):
    if not re.fullmatch("[0-9a-f]{40}", pin) or pin == "0" * 40:
        raise ValueError("expected a full lowercase release commit")
    if (".." in base or base.endswith(".") or any(
            not re.fullmatch(r"\w[\w.-]*", part, re.ASCII) or part.endswith(".lock")
            for part in base.split("/"))):
        raise ValueError("expected a simple literal base branch")
    return CALLER.format(pin=pin, base=base if base == "main" else f"'{base}'").encode("ascii")


def install(repo, expected, *, check=False, previous=None):
    path = repo / WORKFLOW
    for component in (repo, repo / ".git", path.parent.parent, path.parent, path):
        if redirected(component):
            raise ValueError(f"refusing redirected path: {component}")
    if not (repo / ".git").exists():
        raise ValueError("expected a trusted Git checkout")
    if not path.exists():
        if check or previous is not None:
            raise ValueError("missing quality workflow")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as output:
            output.write(expected)
        return
    current = path.read_bytes()
    if current == expected:
        return
    if check or current != previous:
        raise ValueError("workflow drift, refusing to overwrite the existing file")
    with factory_config.atomic_writer(path) as output:
        output.buffer.write(expected)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pin", required=True, help="approved software-factory release commit")
    parser.add_argument("--base", default="main")
    parser.add_argument("--repo-path", type=Path, help="omit for YAML on stdout and SHA256 on stderr")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="fail on drift without writing")
    mode.add_argument("--previous-pin", help="upgrade only an exact generated caller at this commit")
    args = parser.parse_args(argv)
    if not args.repo_path and (args.check or args.previous_pin is not None):
        parser.error("--check and --previous-pin require --repo-path")
    try:
        expected = render(args.pin, args.base)
        digest = hashlib.sha256(expected).hexdigest()
        if args.repo_path is None:
            sys.stdout.buffer.write(expected)
            print(digest, file=sys.stderr)
            return
        previous = render(args.previous_pin, args.base) if args.previous_pin is not None else None
        install(args.repo_path, expected, check=args.check, previous=previous)
        print(digest)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
