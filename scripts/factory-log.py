#!/usr/bin/env python3
"""Append one job event to the resolved progress log.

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
  attempt       per-stage attempt number (<stage>_attempt); omitted when not given
  approved_by   gate owner whose label/comment the scan verified (#7); omitted when not given
  approved_at   timestamp of that verified approval; omitted when not given

Location precedence: FACTORY_PROGRESS env -> config.yaml paths.progress -> derived from
this script's directory. No machine path in source; a missing config fails naming what was tried.
"""
import argparse
import importlib.util
import json
import os
import sys
from datetime import datetime, timezone


def _utc_now():
    """UTC stamp from factory-scan.utc_now() — one definition (#16 C1). The hyphenated
    filename needs importlib; factory-scan resolves locations only in main(), so importing
    it here has no side effects."""
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "factory-scan.py")
    spec = importlib.util.spec_from_file_location("factory_scan", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.utc_now()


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
    p.add_argument("--attempt", type=int, default=None)
    p.add_argument("--approved-by", default="")
    p.add_argument("--approved-at", default="")
    a = p.parse_args()
    event = {
        "ts": _utc_now(),
        "kind": a.kind,
        "item": a.item,
        "stage": a.stage,
        "status": a.status,
        "duration_s": a.duration,
        "worker": a.worker,
        "error": a.error,
        "note": a.note,
    }
    if a.attempt is not None:
        event["attempt"] = a.attempt
    # #7 s4: who approved, from the scan's approval_meta (ordered, bot-comment verified).
    # Additive - omitted when not given, so existing callers and daily-review.py are untouched.
    if a.approved_by:
        event["approved_by"] = a.approved_by
    if a.approved_at:
        event["approved_at"] = a.approved_at
    progress = resolve_progress()
    os.makedirs(os.path.dirname(progress), exist_ok=True)
    with open(progress, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")
    print("logged " + json.dumps({k: event[k] for k in ("kind", "item", "stage", "status")}))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                                   # noqa: BLE001
        print(f"LOG-FAILED {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
