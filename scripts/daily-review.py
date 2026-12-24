#!/usr/bin/env python3
"""Daily self-review: turns the resolved progress log into a chokepoint report.

Run by the daily cron job (no LLM here — the agent reads this output and proposes changes).
  daily-review.py --hours 24

Emits a compact report: stage health, stalls, worker mix, repeated errors, the proposals
already filed so the agent does not duplicate them, and the routine/config drift audit (#27 §4)
so drift between the repo and the runtime becomes a chokepoint the 9am job sees.

Location precedence: FACTORY_PROGRESS env -> config.yaml paths.progress -> derived from this
script's directory. daily-report.json stays derived from dirname(progress), per the approved
spec, so it lands beside the job log with no second path key. No machine path in source.

The drift audit runs sync-runtime.py --check in its own process and only echoes its report
lines; a failed audit is reported, never fatal, because a broken sync must not take the whole
daily review down with it.
"""
import argparse
import json
import os
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import factory_config                                 # noqa: E402

STALL_TICKS = 6          # same item+stage seen this many ticks without moving -> chokepoint
SLOW_SECONDS = 180       # a stage averaging above this is worth a proposal
DRIFT_PREFIXES = ("DRIFT", "USER-CONFIG", "MARKER-DRIFT", "MARKER-MISSING",
                  "MISSING-IN-DEFAULT", "STRAY-RUNTIME", "LOCAL-REF")


def _derived_repo_root():
    """Repo root from where this script lives: dirname(dirname(realpath(__file__)))."""
    return factory_config.derived_repo_root(__file__)


def _expand(value, resolved):
    """Fill {key} placeholders from already-resolved keys; an unknown placeholder is an error."""
    return factory_config._expand(value, resolved)


def parse_config(path):
    """Stdlib-only YAML subset (see factory_config.parse_config); module alias for callers."""
    return factory_config.parse_config(path)


def resolve_progress():
    """FACTORY_PROGRESS -> config paths.progress -> {repo_root}/logs/progress.jsonl.

    Acceptance is the shared rule: only a config declaring owners/gate_owner counts, so the
    daily review reads the repo's job log, never Hermes' home. daily-report.json stays derived
    from dirname(progress).
    """
    derived_root = _derived_repo_root()
    _config_path, cfg = factory_config.find_config(__file__)
    block = cfg.get("paths")
    block = block if isinstance(block, dict) else {}
    resolved = {"local_root": cfg.get("local_root") or derived_root}
    repo_value = block.get("repo_root") or ""
    if repo_value:
        repo_value = _expand(repo_value, resolved)
    repo_root = os.environ.get("FACTORY_REPO") or repo_value or derived_root
    resolved["repo_root"] = repo_root
    cfg_value = block.get("config") or ""
    if cfg_value:
        cfg_value = _expand(cfg_value, resolved)
    resolved["config"] = os.environ.get("FACTORY_CONFIG") or cfg_value or os.path.join(repo_root, "config.yaml")
    progress_value = block.get("progress") or ""
    if progress_value:
        progress_value = _expand(progress_value, resolved)
    return os.environ.get("FACTORY_PROGRESS") or progress_value or os.path.join(repo_root, "logs", "progress.jsonl")


def load(progress):
    if not os.path.isfile(progress):
        return []
    events = []
    for line in open(progress, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def drift_audit():
    """Run sync-runtime.py --check in a child process and surface its report lines (#27 §4).

    Never fatal: the script may be missing (a partial install) or the check may fail (off-default
    HEAD, a bad sync_surface). Both are reported as `failed` so the 9am job sees them, and the
    rest of the review still runs. Output is filtered to report prefixes, sorted, no timestamps.
    """
    script = os.path.join(os.path.dirname(os.path.realpath(__file__)), "sync-runtime.py")
    if not os.path.isfile(script):
        return {"lines": [], "files": [], "failed": "drift audit failed: sync-runtime.py "
                                                    "not installed beside this script"}
    try:
        p = subprocess.run([sys.executable, script, "--check"], capture_output=True, timeout=60)
    except Exception as e:                                   # noqa: BLE001
        return {"lines": [], "files": [],
                "failed": f"drift audit failed: {type(e).__name__}: {e}"}
    out = (p.stdout or b"").decode("utf-8", "replace")
    err = (p.stderr or p.stdout or b"").decode("utf-8", "replace").strip()
    if p.returncode != 0:
        return {"lines": [], "files": [], "failed": f"drift audit failed: {err[:200]}"}
    lines = sorted(l.strip() for l in out.splitlines() if l.strip()
                   and l.split(None, 1)[0] in DRIFT_PREFIXES)
    files = sorted(l.split()[1] for l in lines
                   if l.startswith("USER-CONFIG") and len(l.split()) > 1)
    return {"lines": lines, "files": files, "failed": ""}


def drift_summary(recent, audit):
    """Pending owner decisions from kind=drift events in the window, plus the live audit (#27 §3).

    decision == "pending" counts as awaiting the owner; an owner who answered (keep-runtime /
    adopt-repo) stops counting. Files union the log with what --check sees right now, sorted.
    """
    events = [e for e in recent if e.get("kind") == "drift"]
    pending = sum(1 for e in events if str(e.get("decision") or "pending") == "pending")
    files = sorted({e.get("file") or "" for e in events if e.get("file")} | set(audit["files"]))
    return {"pending_user_decisions": pending, "files": files,
            **({"failed": audit["failed"]} if audit["failed"] else {})}


def main():
    progress = resolve_progress()
    p = argparse.ArgumentParser()
    p.add_argument("--hours", type=int, default=24)
    a = p.parse_args()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=a.hours)
    events = load(progress)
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

    # Drift audit (#27 §4): repo routines/config vs the runtime, and what the owner still owes.
    audit = drift_audit()
    summary = drift_summary(recent, audit)
    print("drift audit " + (" ".join(audit["lines"]) if audit["lines"] else "drift none"))
    if audit["failed"]:
        print(audit["failed"])
    print(f"drift pending_owner_decisions={summary['pending_user_decisions']} "
          f"files={len(summary['files'])}")

    # machine-readable tail for the agent
    os.makedirs(os.path.dirname(progress), exist_ok=True)
    json.dump({"window_hours": a.hours, "ticks": len(ticks), "stages": len(stages),
               "health": {k: {"n": v["n"], "fail": v["fail"], "escalated": v["esc"],
                              "avg_s": round(v["dur"] / v["n"] if v["n"] else 0, 1)}
                          for k, v in health.items()},
               "stalled": [f"{i}/{s}" for (i, s) in stuck],
               "top_errors": [{"error": m, "count": n} for m, n in errs.most_common(8)],
               "drift": summary},
              open(os.path.join(os.path.dirname(progress), "daily-report.json"), "w",
                   encoding="utf-8"), indent=2)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                                   # noqa: BLE001
        print(f"REVIEW-FAILED {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(0)
