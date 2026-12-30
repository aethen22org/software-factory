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
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import factory_config                                 # noqa: E402

try:
    import file_hygiene                              # noqa: E402  (#45 S3)
except ImportError:                                  # a partial install reports, never crashes
    file_hygiene = None

STALL_TICKS = 6          # same item+stage seen this many ticks without moving -> chokepoint
SLOW_SECONDS = 180       # a stage averaging above this is worth a proposal
DECISION_PREFIXES = ("ASSERT-DRIFT", "ASSERT-MISSING", "ASSERT-TARGET-MISSING")
DRIFT_PREFIXES = DECISION_PREFIXES + ("USER-CONFIG", "DRIFT", "DRIFT-DETAIL", "MARKER-DRIFT",
                                     "MARKER-MISSING", "MISSING-IN-DEFAULT", "STRAY-RUNTIME", "LOCAL-REF",
                                     "DESTINATION-PROTECTED", "SURFACE-EMPTY")


parse_config = factory_config.parse_config


def resolve_progress():
    return factory_config.progress_path(__file__)


def run(args, timeout=60):
    """gh CLI call -> (ok, parsed json or text). Never raises: a transport error, a non-zero
    exit or unparsable output is (False, message). Deliberately NOT imported from
    factory-scan.py — the tick stays untouched (#23 C6) and tests patch this module's run().
    Decoded as utf-8 with errors='replace': the daily job runs on a locale host where gh can
    emit CP850/latin-1 bytes (tasklist, accented descriptions), and a decode error must not
    take the whole report down."""
    try:
        p = subprocess.run(args, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except Exception as e:                                   # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
    if p.returncode != 0:
        return False, (p.stderr or p.stdout).strip()[:400]
    body = p.stdout.strip()
    if not body:
        return True, None
    try:
        return True, json.loads(body)
    except json.JSONDecodeError:
        return True, body


def watched_repos(cfg):
    """Repos derived from `owners:` in config.yaml — gh repo list <personal> --json
    nameWithOwner plus gh api orgs/<org>/repos --jq "[.[].full_name]", the same two reads
    repo_list() uses (scripts/factory-scan.py:346-363). -> (sorted list, error list)."""
    owners = cfg.get("owners") or {}
    repos, errs = [], []
    ok, data = run(["gh", "repo", "list", owners.get("personal", "aethen22"),
                    "--json", "nameWithOwner"])
    if ok and isinstance(data, list):
        repos += [r["nameWithOwner"] for r in data
                  if isinstance(r, dict) and r.get("nameWithOwner")]
    else:
        errs.append(f"personal repos: {str(data)[:120]}")
    org = owners.get("org")
    if org:
        ok, data = run(["gh", "api", f"orgs/{org}/repos", "--jq", "[.[].full_name]"])
        if ok and isinstance(data, list):
            repos += [r for r in data if isinstance(r, str) and r]
        else:
            errs.append(f"org repos: {str(data)[:120]}")
    return sorted(set(repos)), errs


def _missing_labels(repo, wanted):
    ok, pages = run(["gh", "api", "--paginate", "--slurp", f"repos/{repo}/labels?per_page=100"])
    if not ok:
        return [], str(pages)[:120] or "unreadable label page"
    if (not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages)
            or not all(isinstance(row, dict) and isinstance(row.get("name"), str)
                       for page in pages for row in page)):
        return [], "unreadable label page"
    have = {row["name"] for page in pages for row in page}
    return sorted(w for w in wanted if w not in have), ""


def label_bootstrap(cfg):
    """Compare every label page with working_labels. The default gh label list
    stops after 30 labels, hiding locks on larger repositories. -> {"repos": n, "gaps": {repo: [missing labels sorted]},
    "unknown": [repos sorted], "unknown_errors": {repo: short error}}.

    Fail-closed: a repo whose label read fails, exits non-zero or is unparsable goes to
    'unknown' — never reported as zero gaps, and never suppressing the other repos. A config
    with no working_labels marks every repo unknown rather than claiming nothing is missing.
    Daily path only: the tick's monitor digest must stay byte-stable (#23 C6), and a review
    tick is already exactly three gh reads (#23 C4/F4)."""
    working = cfg.get("working_labels")
    wanted = (sorted(v for v in working.values() if isinstance(v, str) and v)
              if isinstance(working, dict) else [])
    repos, list_errs = watched_repos(cfg)
    gaps, unknown_errors = {}, {}
    if not wanted:
        unknown_errors = dict.fromkeys(repos, "config.yaml declares no working_labels")
    else:
        for r in repos:
            missing, error = _missing_labels(r, wanted)
            if error:
                unknown_errors[r] = error
            elif missing:
                gaps[r] = missing
    if not repos and list_errs:
        for e in list_errs:
            unknown_errors[f"repo-list:{e.split(':', 1)[0]}"] = e[:120]
    unknown = sorted(unknown_errors)
    return {"repos": len(repos), "gaps": gaps, "unknown": unknown,
            "unknown_errors": {r: unknown_errors[r] for r in unknown}}


def bootstrap_lines(lb):
    """The output contract: summary line first, then sorted gap lines, then sorted unknown
    lines, and 'label-bootstrap gaps none' only when there is no gap AND no unknown. No
    timestamps, deterministic ordering, so the daily report diffs cleanly."""
    total = sum(len(v) for v in lb["gaps"].values())
    lines = [f"label_bootstrap repos={lb['repos']} gaps={total} unknown={len(lb['unknown'])}"]
    for repo in sorted(lb["gaps"]):
        for label in lb["gaps"][repo]:
            lines.append(f"label-bootstrap missing {repo} {label}")
    for repo in lb["unknown"]:
        lines.append(f"label-bootstrap unknown {repo} {lb['unknown_errors'].get(repo, '')}")
    if total == 0 and not lb["unknown"]:
        lines.append("label-bootstrap gaps none")
    return lines


def load(progress):
    if not os.path.isfile(progress):
        return []
    events = []
    with open(progress, encoding="utf-8") as fh:
        for line in fh:
            try:
                event = json.loads(line)
                if isinstance(event, dict):
                    events.append(event)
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
        p = subprocess.run([sys.executable, script, "--check", "--user-paths"], capture_output=True, timeout=60,
                           env=dict(os.environ, FACTORY_AUDIT="1"))
    except Exception as e:                                   # noqa: BLE001
        return {"lines": [], "files": [],
                "failed": f"drift audit failed: {type(e).__name__}: {e}"}
    out = (p.stdout or b"").decode("utf-8", "replace")
    err = (p.stderr or p.stdout or b"").decode("utf-8", "replace").strip()
    if p.returncode != 0:
        return {"lines": [], "files": [], "failed": f"drift audit failed: {err[:200]}"}
    return _parse_audit(out)


def _parse_audit(out):
    lines, groups = [], {}
    files = set()
    for line in out.splitlines():
        code, _, rest = line.strip().partition(" ")
        if code == "USER-PATHS":
            try:
                groups = json.loads(rest)
            except ValueError:
                return {"lines": [], "files": [], "failed": "drift audit failed: unreadable user paths"}
        if code in DRIFT_PREFIXES:
            lines.append(line.strip())
        if code in DECISION_PREFIXES and rest:
            files.add(rest.split()[0])
    return {"lines": sorted(lines), "files": sorted(files), "user_config": groups, "failed": ""}


def drift_summary(recent, audit, cfg=None):
    """Only live assertions require an owner decision. Keep user-owned groups informational."""
    assertions = set(audit["files"])
    definitions = dict(factory_config.assert_surface(cfg or {}))
    groups = {root: set(paths) for root, paths in audit.get("user_config", {}).items()}
    answers = {}
    for event in recent:
        path = event.get("file")
        if event.get("kind") != "drift" or not path:
            continue
        answers[path] = event.get("decision") or "pending"
        if path in definitions or str(event.get("runtime_state")).startswith("ASSERT-"):
            assertions.add(path)
        elif paths := event.get("user_paths"):
            groups.setdefault(path, set()).update(paths)
        elif path not in assertions and path not in groups:
            # Earlier pings recorded one row per file.
            root = next((r for r in groups if path.startswith(r + "/")), path)
            groups.setdefault(root, set()).add(path)
    answered = {key for key, answer in answers.items() if answer != "pending"}
    unresolved = [paths - answered for root, paths in groups.items() if root not in answered]
    return {"pending_user_decisions": len(assertions - answered),
            "user_config_roots": sum(bool(paths) for paths in unresolved),
            "user_config_paths": sum(map(len, unresolved)),
            "files": sorted(assertions.union(*groups.values())),
            **({"failed": audit["failed"]} if audit["failed"] else {})}


def skill_evidence(events, cfg):
    """Index launches across the window boundary; count only in-window stage results."""
    launches = {}
    for e in events:
        key = (e.get("item"), e.get("stage"), e.get("attempt"))
        if e.get("kind") == "spawn" and e.get("status") == "ok" and all(key):
            launches[key] = e.get("skills")

    def evidence(e):
        stage = e.get("stage") or "unknown"
        names = launches.get((e.get("item"), stage, e.get("attempt")))
        source = "observed" if names else "candidate"
        names = names or (cfg.get("stage_skills") or {}).get(stage)
        if (not isinstance(names, list) or not names or
                not all(isinstance(n, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", n) for n in names)):
            return stage, "unknown", ()
        return stage, source, tuple(f"skills/{n}/SKILL.md" for n in names)

    return evidence


def evidence_rows(counts):
    return [{"stage": stage, "source": source, "paths": list(paths), "count": n}
            for (stage, source, paths), n in sorted(counts.items())]


def evidence_text(rows):
    return "; ".join(f"{r['stage']} {r['source']} x{r['count']} {','.join(r['paths'])}".rstrip()
                     for r in rows)


def timing_key(event):
    item, stage, attempt = event.get("item"), event.get("stage"), event.get("attempt")
    # True and 1.0 both compare equal to attempt 1 in a Python dictionary.
    if isinstance(item, str) and item and isinstance(stage, str) and stage and type(attempt) is int:
        return item, stage, attempt
    return None


def positive_duration(event):
    value = event.get("duration_s")
    if not factory_config.valid_duration(value):
        return None
    seconds = float(value)
    return seconds if seconds > 0 else None


def summary_spans(events):
    """Keep the first usable transcript measurement per attempt, even outside the window."""
    spans = {}
    for event in events:
        if event.get("kind") != "worker-summary":
            continue
        key = timing_key(event)
        seconds = positive_duration(event)
        if key is not None and seconds is not None:
            spans.setdefault(key, seconds)
    return spans


def _stage_health(stages, events, cfg):
    health = defaultdict(lambda: {"n": 0, "fail": 0, "esc": 0, "dur": 0.0, "timed": 0, "workers": Counter()})
    evidence = skill_evidence(events, cfg)
    spans = summary_spans(events)
    by_stage, by_item, by_error = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    for e in stages:
        role = evidence(e)
        stage = role[0]
        by_stage[stage][role] += 1
        by_item[e.get("item") or "unknown", stage][role] += 1
        if e.get("error"):
            by_error[e["error"]][role] += 1
        h = health[stage]
        h["n"] += 1
        if e.get("status") == "fail":
            h["fail"] += 1
        if e.get("status") == "escalated":
            h["esc"] += 1
        seconds = positive_duration(e)
        if seconds is None and e.get("status") in ("ok", "fail", "blocked", "escalated"):
            seconds = spans.get(timing_key(e))
        if seconds is not None:
            h["dur"] += seconds
            h["timed"] += 1
        h["workers"][e.get("worker") or "none"] += 1
    return health, by_stage, by_item, by_error


def _print_health(health, by_stage):
    for stage in sorted(health):
        h = health[stage]
        avg = h["avg_s"] = h["dur"] / h["timed"] if h["timed"] else 0
        flag = ""
        if h["n"] and h["fail"] / h["n"] > 0.2:
            flag = " CHOKEPOINT:failure-rate"
        if avg > SLOW_SECONDS:
            flag += " CHOKEPOINT:slow"
        print(f"stage {stage} n={h['n']} fail={h['fail']} escalated={h['esc']} avg_s={avg:.0f} "
              f"workers={dict(sorted(h['workers'].items()))}{flag} skills={evidence_text(evidence_rows(by_stage[stage]))}")


def _stalls_and_errors(by_item, by_error):
    stuck = [(k, sum(c.values())) for k, c in sorted(by_item.items()) if sum(c.values()) >= STALL_TICKS]
    stalls = [{"item": i, "stage": s, "count": n, "skills": evidence_rows(by_item[i, s])}
              for (i, s), n in stuck]
    if stuck:
        for r in stalls:
            print(f"CHOKEPOINT:stalled {r['item']}/{r['stage']}={r['count']} skills={evidence_text(r['skills'])}")
    else:
        print("stalled none")

    errors = [{"error": msg, "count": sum(c.values()), "skills": evidence_rows(c)}
              for msg, c in sorted(by_error.items(), key=lambda p: (-sum(p[1].values()), p[0]))[:8]]
    for r in errors:
        print(f"error x{r['count']} {r['error'][:120]} skills={evidence_text(r['skills'])}")

    return stuck, stalls, errors


def _report_drift(recent, cfg):
    # Drift audit (#27 §4): repo routines/config vs the runtime, and what the owner still owes.
    audit = drift_audit()
    summary = drift_summary(recent, audit, cfg)
    print(f"declared_surface install={len(factory_config.sync_surface(cfg))} "
          f"assert={len(factory_config.assert_surface(cfg))}")
    if audit["lines"]:
        print("drift audit " + "\n".join(audit["lines"]))
    if audit["failed"]:
        print(audit["failed"])
    print(f"drift pending_owner_decisions={summary['pending_user_decisions']} "
          f"files={len(summary['files'])} user_config_roots={summary['user_config_roots']} "
          f"user_config_paths={summary['user_config_paths']}")

    return summary


def _report_labels(cfg):
    # working-label bootstrap (#28 C4): daily path only, never the tick. Fail-closed —
    # anything unreadable is reported as unknown, never as "gaps none".
    try:
        lb = label_bootstrap(cfg)
    except Exception as e:                                   # noqa: BLE001
        lb = {"repos": 0, "gaps": {}, "unknown": ["bootstrap-check"],
              "unknown_errors": {"bootstrap-check": f"{type(e).__name__}: {e}"[:120]}}
    for line in bootstrap_lines(lb):
        print(line)

    return lb


def _report_ci(cfg):
    try:
        import daily_ci
        result = daily_ci.report(run, cfg, datetime.now().astimezone())
    except ImportError:
        result = {"status": "unavailable", "failed_jobs": [], "findings": []}
    print("main_ci", json.dumps(result, sort_keys=True))
    return result


def _cleanup(mode, cfg, progress):
    if mode == "off":
        print("cleanup off")
    elif file_hygiene is None:
        print("cleanup unavailable: file_hygiene.py not installed beside this script")
    else:
        try:
            loc = file_hygiene.resolve(cfg)
            result = file_hygiene.plan(loc, cfg, apply=(mode == "apply"))
            for line in sorted(result["lines"]):
                print(line)
            print("cleanup mode=" + mode + " "
                  + " ".join(f"{k}={v}" for k, v in sorted(result["counts"].items())))
            if mode == "apply":
                event = dict(file_hygiene.cleanup_event(result["counts"], mode),
                             ts=datetime.now(timezone.utc).isoformat())
                factory_config.append_progress(progress, json.dumps(event, sort_keys=True) + "\n")
        except Exception as e:                            # noqa: BLE001
            print(f"cleanup failed {type(e).__name__}: {str(e)[:160]}")


def _cleanup_mode(a, cfg):
    mode = (a.cleanup or str(cfg.get("cleanup_mode") or "off")).strip().lower()
    if mode not in ("dry", "apply", "off"):
        mode = "off"
    # Only the daily job applies the configured default. A manual run needs
    # an explicit --cleanup apply, even when run by the orchestrator.
    if mode == "apply" and not a.cleanup and os.environ.get("FACTORY_DAILY") != "1":
        mode = "off"
    if mode == "apply" and (not file_hygiene or not file_hygiene.authorized(file_hygiene.resolve(cfg))):
        print("cleanup blocked: daily/orchestrator authority required", file=sys.stderr)
        sys.exit(1)
    return mode


def main():
    progress = resolve_progress()
    _config_path, cfg = factory_config.find_config(__file__)
    p = argparse.ArgumentParser()
    p.add_argument("--hours", type=int, default=24)
    p.add_argument("--cleanup", choices=("dry", "apply", "off"), default=None,
                   help="#45 S3: defaults to config cleanup_mode; dry reports counts and writes nothing")
    a = p.parse_args()
    mode = _cleanup_mode(a, cfg)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=a.hours)
    events = load(progress)
    recent = []
    for e in events:
        ts = factory_config.progress_time(e)
        if ts is not None and ts >= cutoff:
            recent.append(e)

    ticks = [e for e in recent if e.get("kind") == "tick"]
    stages = [e for e in recent if e.get("kind") == "stage"]

    print(f"WINDOW hours={a.hours} events={len(recent)} ticks={len(ticks)} stages={len(stages)}")
    print(f"ticks actionable={sum(1 for t in ticks if t.get('actionable'))} "
          f"tick_errors={sum(t.get('errors', 0) for t in ticks)}")

    health, by_stage, by_item, by_error = _stage_health(stages, events, cfg)
    _print_health(health, by_stage)
    stuck, stalls, errors = _stalls_and_errors(by_item, by_error)
    proposals = [e for e in recent if e.get("kind") == "proposal"]
    print(f"proposals filed in window={len(proposals)}")
    for e in proposals[:10]:
        print(f"  proposal {e.get('item')} {e.get('note','')[:100]}")

    ci = _report_ci(cfg)
    summary = _report_drift(recent, cfg)
    lb = _report_labels(cfg)

    # Publish the reviewed evidence before any cleanup. If the report cannot
    # be written, keep both the previous report and its source files for retry.
    # An explicit preview is read-only, even for the report.
    if a.cleanup != "dry":
        folder = os.path.dirname(os.path.abspath(progress))
        os.makedirs(folder, exist_ok=True)
        factory_config.save_json(os.path.join(folder, "daily-report.json"), {
            "window_hours": a.hours, "ticks": len(ticks), "stages": len(stages),
            "health": {k: {"n": v["n"], "fail": v["fail"], "escalated": v["esc"],
                           "avg_s": round(v["avg_s"], 1),
                           "skills": evidence_rows(by_stage[k])}
                       for k, v in sorted(health.items())},
            "stalled": [f"{i}/{s}" for (i, s), n in stuck],
            "stall_evidence": stalls, "top_errors": errors,
            "main_ci": ci, "drift": summary, "label_bootstrap": lb,
        })

    _cleanup(mode, cfg, progress)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                                   # noqa: BLE001
        print(f"REVIEW-FAILED {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(0)
