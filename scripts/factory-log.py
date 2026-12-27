#!/usr/bin/env python3
"""Append one job event to the resolved progress log.

Every stage run must log itself, otherwise the daily review has nothing to analyse:
  factory-log.py --item Aethen22/Infra#42 --stage triage --status ok --duration 34 --worker strata
  factory-log.py --item aethen22org/Infra#7 --stage coding --status fail --duration 210 --worker codex --error "tests failed"

Schema (one JSON object per line):
  ts            ISO8601 UTC
  kind          "tick" | "stage" | "proposal" | "sync" | "merge" | "drift"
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
  thought       public progress summary for the run (#45 S2), <= 1200 chars
  commands      deduplicated shell commands executed, <= 40 entries of <= 200 chars
  tools         sorted deduplicated tool names used, <= 20
  answers       the agent's own output blocks, <= 3000 chars
  actions       pipeline side effects: label-add:/label-remove:/gate:/commit:/push:/pr:/
                tests:/findings:/verdict:
  tool_calls    integer tool-call count from the run footer

Enriched values pass through log_enrich.sanitize(): credential shapes and high-entropy runs
become <redacted>. The log is local, but daily-review echoes it into reports.

Location precedence: FACTORY_PROGRESS env -> config.yaml paths.progress -> derived from
this script's directory. No machine path in source; a missing config fails naming what was tried.
"""
import argparse
import importlib.util
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import factory_config                                 # noqa: E402
import log_enrich                                     # noqa: E402  (#45 S2)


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
    return factory_config.derived_repo_root(__file__)


def _expand(value, resolved):
    """Fill {key} placeholders from already-resolved keys; an unknown placeholder is an error."""
    return factory_config._expand(value, resolved)


def parse_config(path):
    """Stdlib-only YAML subset (see factory_config.parse_config); module alias for callers."""
    return factory_config.parse_config(path)


def resolve_progress():
    """FACTORY_PROGRESS -> config paths.progress -> {repo_root}/logs/progress.jsonl.

    Acceptance is the shared rule: only a config declaring owners/gate_owner counts, so a
    runtime copy never logs into Hermes' home through Hermes' own config.yaml.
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
    # #45 S2: optional agent detail. Omitted fields stay out of the event, so a caller using
    # the mandatory one-line form produces exactly the old schema.
    p.add_argument("--thought", default="")
    p.add_argument("--commands", action="append", default=[])
    p.add_argument("--tools", default="")
    p.add_argument("--answer", default="")
    p.add_argument("--actions", action="append", default=[])
    p.add_argument("--tool-calls", type=int, default=None)
    p.add_argument("--transcript", default="",
                   help="worker run output to extract detail from (runs/<key>-<stage>-<n>.out)")
    a = p.parse_args()
    if not factory_config.valid_duration(a.duration):
        p.error("--duration must be elapsed seconds from 0 through 86400. For longer runs use --transcript.")
    event = {
        "ts": _utc_now(),
        "kind": a.kind,
        "item": a.item,
        "stage": a.stage,
        "status": a.status,
        "duration_s": a.duration,
        "worker": a.worker,
        "error": log_enrich.sanitize(a.error, 1000),
        "note": log_enrich.sanitize(a.note, 1000),
    }
    if a.attempt is not None:
        event["attempt"] = a.attempt
    # #7 s4: who approved, from the scan's approval_meta (ordered, bot-comment verified).
    # Additive - omitted when not given, so existing callers and daily-review.py are untouched.
    if a.approved_by:
        event["approved_by"] = a.approved_by
    if a.approved_at:
        event["approved_at"] = a.approved_at
    # #45 review-2 F26: appended CLI values split on commas/newlines; a literal comma is
    # written as \,. Repeated flags stay one-entry-per-value, so both forms work.
    detail = log_enrich.fields(thought=a.thought, commands=log_enrich.cli_values(a.commands),
                               tools=a.tools, answers=a.answer,
                               actions=log_enrich.cli_values(a.actions), tool_calls=a.tool_calls)
    if a.transcript:
        tx = log_enrich.extract_transcript(a.transcript)
        for key in log_enrich.FIELD_KEYS:
            if key not in detail and tx.get(key):
                detail[key] = tx[key]
        if not a.duration and tx.get("duration_s"):
            event["duration_s"] = tx["duration_s"]
    event.update(detail)
    progress = resolve_progress()
    factory_config.append_progress(progress, json.dumps(event, sort_keys=True) + "\n")
    print("logged " + json.dumps({k: event[k] for k in ("kind", "item", "stage", "status")}))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                                   # noqa: BLE001
        print(f"LOG-FAILED {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
