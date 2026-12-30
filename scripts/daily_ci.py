"""Read the current morning's main-branch CI without running jobs or exposing logs."""
import json
import re
import tempfile
from datetime import datetime
from pathlib import Path

import factory_config

REPO = "aethen22org/software-factory"
WORKFLOW = ".github/workflows/quality.yml"
JOBS = ("lint-workflow", "coverage", "security", "controls", "sonar", "factory-quality")
REPORTS = {"security": ("security-report", "quality.json"), "sonar": ("sonar-report", "sonar.json")}


def _api(run, path):
    ok, data = run(["gh", "api", f"repos/{REPO}/{path}"])
    if not ok or not isinstance(data, dict):
        raise ValueError("unavailable CI data")
    return data


def _identity(record):
    if (record["event"] != "schedule" or record["head_branch"] != "main"
            or record["path"] != WORKFLOW or record["repository"]["full_name"].lower() != REPO
            or record["head_repository"]["full_name"].lower() != REPO
            or not re.fullmatch("[0-9a-f]{40}", record["head_sha"])
            or any(type(record[k]) is not int or record[k] < 1 for k in ("id", "run_attempt"))):
        raise ValueError("unexpected run")


def _job_results(run, run_id, attempt, head):
    data = _api(run, f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    jobs = data["jobs"]
    if len(jobs) != data["total_count"]:
        raise ValueError("truncated jobs")
    results = {}
    for job in jobs:
        name = job["name"].removeprefix("quality / ")
        if (job["name"] != "quality / " + name or name not in JOBS or name in results
                or job["run_id"] != run_id or job["head_sha"] != head
                or job.get("run_attempt", attempt) != attempt or job["status"] != "completed"):
            raise ValueError("unexpected job")
        results[name] = job["conclusion"]
    return results


def _finding(row, job):
    # No free-form scanner messages, source snippets or logs in the agent's input.
    fields = {"tool": "sonar"} if job == "sonar" else {}
    for key in ("tool", "rule", "path", "package", "version"):
        value = row.get(key)
        if isinstance(value, str) and re.fullmatch(r"[\w./@:+~-]{1,180}", value):
            fields[key] = value
    return fields


def _findings(run, run_id, head, job):
    artifact, filename = REPORTS[job]
    with tempfile.TemporaryDirectory() as folder:
        ok, _ = run(["gh", "run", "download", str(run_id), "--repo", REPO,
                     "--name", artifact, "--dir", folder])
        path = Path(folder).resolve() / filename
        if not ok or not path.is_file() or path.resolve() != path or path.stat().st_size > 4_000_000:
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
    if data["head"] != head:
        return []
    rows = data["issues" if job == "sonar" else "findings"]
    return [_finding(row, job) for row in rows if not row.get("exception")][:8]


def _completed(run, record, result):
    run_id, attempt, head = record["id"], record["run_attempt"], record["head_sha"]
    jobs = _job_results(run, run_id, attempt, head)
    failed = [name for name in JOBS if jobs.get(name) != "success"]
    result["failed_jobs"] = failed
    result["status"] = "passed" if not failed and record["conclusion"] == "success" else "failed"
    for job in REPORTS:
        # Artifact names may be reused across attempts. Never attribute old results to a rerun.
        if jobs.get(job) == "failure" and attempt == 1:
            try:
                result["findings"].extend(_findings(run, run_id, head, job))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue  # retain the failed job and run link even if its artifact is unreadable


def report(run, cfg, now):
    """Use the host's local review date. Never substitute a PR or yesterday's success."""
    result = {"status": "unavailable", "failed_jobs": [], "findings": []}
    try:
        runs = _api(run, "actions/workflows/quality.yml/runs?branch=main&event=schedule&per_page=1")
        if runs["total_count"] == 0 and runs["workflow_runs"] == []:
            return dict(result, status="missing")
        record, = runs["workflow_runs"]
        _identity(record)
        run_id, head = record["id"], record["head_sha"]
        result.update(head=head, url=f"https://github.com/{REPO}/actions/runs/{run_id}")
        created = datetime.fromisoformat(record["created_at"])
        if created.tzinfo is None or created > now:
            return result
        if created.astimezone(now.tzinfo).date() != now.date():
            return dict(result, status="stale")
        ref = _api(run, "git/ref/heads/main")
        if ref["object"]["sha"] != head:
            return dict(result, status="stale")
        factory_config.verify_ci_workflow(_api(run, f"contents/{WORKFLOW}?ref={head}"),
                                          factory_config.ci_workflow_pin(cfg, REPO))
        if record["status"] == "completed":
            _completed(run, record, result)
        else:
            result["status"] = "pending"
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        result["status"] = "unavailable"
    return result
