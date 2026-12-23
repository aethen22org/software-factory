#!/usr/bin/env python3
"""Daily self-review: turns the resolved progress log into a chokepoint report.

Run by the daily cron job (no LLM here — the agent reads this output and proposes changes).
  daily-review.py --hours 24

Emits a compact report: stage health, stalls, worker mix, repeated errors, and the
proposals already filed so the agent does not duplicate them.

Location precedence: FACTORY_PROGRESS env -> config.yaml paths.progress -> derived from this
script's directory. daily-report.json stays derived from dirname(progress), per the approved
spec, so it lands beside the job log with no second path key. No machine path in source.
"""
import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

STALL_TICKS = 6          # same item+stage seen this many ticks without moving -> chokepoint
SLOW_SECONDS = 180       # a stage averaging above this is worth a proposal


def _derived_repo_root():
    """Repo root from where this script lives: dirname(dirname(realpath(__file__)))."""
    return os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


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


def resolve_progress():
    """FACTORY_PROGRESS -> config paths.progress -> {repo_root}/logs/progress.jsonl."""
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

    # machine-readable tail for the agent
    os.makedirs(os.path.dirname(progress), exist_ok=True)
    json.dump({"window_hours": a.hours, "ticks": len(ticks), "stages": len(stages),
               "health": {k: {"n": v["n"], "fail": v["fail"], "escalated": v["esc"],
                              "avg_s": round(v["dur"] / v["n"] if v["n"] else 0, 1)}
                          for k, v in health.items()},
               "stalled": [f"{i}/{s}" for (i, s) in stuck],
               "top_errors": [{"error": m, "count": n} for m, n in errs.most_common(8)]},
              open(os.path.join(os.path.dirname(progress), "daily-report.json"), "w",
                   encoding="utf-8"), indent=2)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                                   # noqa: BLE001
        print(f"REVIEW-FAILED {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(0)
