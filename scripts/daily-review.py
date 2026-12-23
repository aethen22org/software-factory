#!/usr/bin/env python3
"""Daily self-review: turns logs/progress.jsonl into a chokepoint report.

Run by the daily cron job (no LLM here — the agent reads this output and proposes changes).
  daily-review.py --hours 24

Emits a compact report: stage health, stalls, worker mix, repeated errors, and the
proposals already filed so the agent does not duplicate them.
"""
import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

PROGRESS = os.environ.get("FACTORY_PROGRESS", r"C:\github\software-factory\logs\progress.jsonl")
STALL_TICKS = 6          # same item+stage seen this many ticks without moving -> chokepoint
SLOW_SECONDS = 180       # a stage averaging above this is worth a proposal


def load():
    if not os.path.isfile(PROGRESS):
        return []
    events = []
    for line in open(PROGRESS, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--hours", type=int, default=24)
    a = p.parse_args()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=a.hours)
    events = load()
    recent = []
    for e in events:
        try:
            ts = datetime.fromisoformat(e.get("ts", ""))
        except ValueError:
            continue
        if ts >= cutoff:
            recent.append(e)

    ticks = [e for e in recent if e.get("kind") == "tick"]
    stages = [e for e in recent if e.get("kind") == "stage"]

    print(f"WINDOW hours={a.hours} events={len(recent)} ticks={len(ticks)} stages={len(stages)}")
    print(f"ticks actionable={sum(1 for t in ticks if t.get('actionable'))} "
          f"tick_errors={sum(t.get('errors', 0) for t in ticks)}")

    health = defaultdict(lambda: {"n": 0, "fail": 0, "esc": 0, "dur": 0.0, "workers": Counter()})
    for e in stages:
        h = health[e.get("stage") or "unknown"]
        h["n"] += 1
        if e.get("status") == "fail":
            h["fail"] += 1
        if e.get("status") == "escalated":
            h["esc"] += 1
        h["dur"] += float(e.get("duration_s") or 0)
        h["workers"][e.get("worker") or "none"] += 1
    for stage in sorted(health):
        h = health[stage]
        avg = h["dur"] / h["n"] if h["n"] else 0
        flag = ""
        if h["n"] and h["fail"] / h["n"] > 0.2:
            flag = " CHOKEPOINT:failure-rate"
        if avg > SLOW_SECONDS:
            flag += " CHOKEPOINT:slow"
        print(f"stage {stage} n={h['n']} fail={h['fail']} escalated={h['esc']} avg_s={avg:.0f} "
              f"workers={dict(h['workers'])}{flag}")

    stall = Counter((e.get("item"), e.get("stage")) for e in stages)
    stuck = [k for k, n in stall.items() if n >= STALL_TICKS]
    if stuck:
        print("CHOKEPOINT:stalled " + "; ".join(f"{i}/{s}={n}" for (i, s), n in sorted(stuck)))
    else:
        print("stalled none")

    errs = Counter(e.get("error") for e in stages if e.get("error"))
    for msg, n in errs.most_common(8):
        print(f"error x{n} {msg[:120]}")

    proposals = [e for e in recent if e.get("kind") == "proposal"]
    print(f"proposals filed in window={len(proposals)}")
    for e in proposals[:10]:
        print(f"  proposal {e.get('item')} {e.get('note','')[:100]}")

    # machine-readable tail for the agent
    json.dump({"window_hours": a.hours, "ticks": len(ticks), "stages": len(stages),
               "health": {k: {"n": v["n"], "fail": v["fail"], "escalated": v["esc"],
                              "avg_s": round(v["dur"] / v["n"] if v["n"] else 0, 1)}
                          for k, v in health.items()},
               "stalled": [f"{i}/{s}" for (i, s) in stuck],
               "top_errors": [{"error": m, "count": n} for m, n in errs.most_common(8)]},
              open(os.path.join(os.path.dirname(PROGRESS), "daily-report.json"), "w",
                   encoding="utf-8"), indent=2)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                                   # noqa: BLE001
        print(f"REVIEW-FAILED {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(0)
