#!/usr/bin/env python3
"""Append one job event to logs/progress.jsonl.

Every stage run must log itself, otherwise the daily review has nothing to analyse:
  factory-log.py --item Aethen22/Infra#42 --stage triage --status ok --duration 34 --worker strata
  factory-log.py --item aethen22org/Infra#7 --stage coding --status fail --duration 210 --worker codex --error "tests failed"

Schema (one JSON object per line):
  ts            ISO8601 UTC
  kind          "tick" | "stage" | "proposal" | "sync" | "merge"
  item          repo#issue or project:org/n/card/id
  stage         triage | spec | coding | review | adversary | merge
  status        ok | fail | escalated | blocked | skipped
  duration_s    float
  worker        codex | strata | hermes | none
  error         short message, "" when ok
  note          optional context for the daily review
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

PROGRESS = os.environ.get("FACTORY_PROGRESS", r"C:\github\software-factory\logs\progress.jsonl")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--item", default="")
    p.add_argument("--stage", default="")
    p.add_argument("--status", default="ok")
    p.add_argument("--duration", type=float, default=0.0)
    p.add_argument("--worker", default="none")
    p.add_argument("--error", default="")
    p.add_argument("--note", default="")
    p.add_argument("--kind", default="stage")
    a = p.parse_args()
    event = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "kind": a.kind,
        "item": a.item,
        "stage": a.stage,
        "status": a.status,
        "duration_s": a.duration,
        "worker": a.worker,
        "error": a.error,
        "note": a.note,
    }
    os.makedirs(os.path.dirname(PROGRESS), exist_ok=True)
    with open(PROGRESS, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")
    print("logged " + json.dumps({k: event[k] for k in ("kind", "item", "stage", "status")}))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                                   # noqa: BLE001
        print(f"LOG-FAILED {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
