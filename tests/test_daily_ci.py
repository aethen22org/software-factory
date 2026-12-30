"""Exercise scheduled main quality evidence with offline GitHub responses."""
import base64
import hashlib
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
try:
    import daily_ci
finally:
    sys.path.pop(0)

REPO = "aethen22org/software-factory"
HEAD = "a" * 40
OTHER = "b" * 40
NOW = datetime(2026, 1, 16, 9, tzinfo=timezone(timedelta(hours=1)))
URL = f"https://github.com/{REPO}/actions/runs/123"
PATH = ".github/workflows/quality.yml"
CALLER = (ROOT / PATH).read_bytes()
CFG = {"ci_repositories": {REPO: hashlib.sha256(CALLER).hexdigest()}}


class DailyCITest(unittest.TestCase):
    def setUp(self):
        repository = {"id": 789, "full_name": REPO, "default_branch": "main"}
        self.run_row = dict(id=123, run_attempt=1, html_url=URL, path=PATH, event="schedule",
                            repository=repository, head_repository=repository.copy(),
                            head_branch="main", head_sha=HEAD, created_at="2026-01-16T07:02:00Z",
                            status="completed", conclusion="success")
        self.rows = [self.run_row]
        self.jobs = [dict(id=i, name="quality / " + name, run_id=123, run_attempt=1,
                          head_sha=HEAD, status="completed", conclusion="success")
                     for i, name in enumerate(("lint-workflow", "coverage", "security", "controls",
                                               "sonar", "factory-quality"), 1)]
        self.artifact = None

    def gh(self, argv):
        if argv[:3] == ["gh", "run", "download"]:
            self.assertEqual(argv[3], "123")
            self.assertEqual(argv[argv.index("--repo") + 1], REPO)
            sonar = "issues" in self.artifact
            self.assertEqual(argv[argv.index("--name") + 1], "sonar-report" if sonar else "security-report")
            folder = Path(argv[argv.index("--dir") + 1])
            folder.mkdir(parents=True, exist_ok=True)
            (folder / ("sonar.json" if sonar else "quality.json")).write_text(json.dumps(self.artifact), encoding="utf-8")
            return True, None
        self.assertEqual(argv[:2], ["gh", "api"])
        endpoint = urlsplit(argv[-1])
        prefix = f"repos/{REPO}/"
        self.assertTrue(endpoint.path.startswith(prefix))
        route = endpoint.path.removeprefix(prefix)
        query = parse_qs(endpoint.query)
        if route == "actions/workflows/quality.yml/runs":
            self.assertEqual(query, {"branch": ["main"], "event": ["schedule"], "per_page": ["1"]})
            return True, {"workflow_runs": self.rows, "total_count": len(self.rows)}
        if route == "git/ref/heads/main":
            return True, {"ref": "refs/heads/main", "object": {"type": "commit", "sha": HEAD}}
        if route == "contents/" + PATH:
            self.assertEqual(query, {"ref": [HEAD]})
            return True, dict(type="file", path=PATH, encoding="base64", content=base64.b64encode(CALLER).decode())
        self.assertEqual(route, "actions/runs/123/attempts/1/jobs")
        self.assertEqual(query, {"per_page": ["100"]})
        return True, {"jobs": self.jobs, "total_count": len(self.jobs)}

    def test_completed_run_requires_the_aggregate_and_every_job_at_this_sha(self):
        result = daily_ci.report(self.gh, CFG, NOW)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["url"], URL)
        self.jobs[0]["head_sha"] = OTHER
        self.assertEqual(daily_ci.report(self.gh, CFG, NOW)["status"], "unavailable")
        self.jobs[0]["head_sha"] = HEAD
        self.jobs.pop()
        self.assertEqual(daily_ci.report(self.gh, CFG, NOW)["status"], "failed")

    def test_missing_and_pending(self):
        self.run_row.update(status="in_progress", conclusion=None)
        result = daily_ci.report(self.gh, CFG, NOW)
        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["url"], URL)
        self.rows.clear()
        self.assertEqual(daily_ci.report(self.gh, CFG, NOW)["status"], "missing")

    def test_previous_day_and_outdated_head_never_count(self):
        self.run_row["created_at"] = "2026-01-15T07:02:00Z"
        self.assertEqual(daily_ci.report(self.gh, CFG, NOW)["status"], "stale")
        self.run_row.update(created_at="2026-01-16T07:02:00Z", head_sha=OTHER)
        self.assertEqual(daily_ci.report(self.gh, CFG, NOW)["status"], "stale")

    def test_wrong_event_repository_branch_or_caller_never_counts(self):
        foreign = {"id": 999, "full_name": "other/repo"}
        for change in (dict(event="pull_request"), dict(repository=foreign), dict(head_repository=foreign),
                       dict(head_branch="dev"), dict(path=".github/workflows/other.yml")):
            with self.subTest(change=change):
                self.rows = [dict(self.run_row, **change)]
                self.assertEqual(daily_ci.report(self.gh, CFG, NOW)["status"], "unavailable")
        self.rows = [self.run_row]
        unapproved = {"ci_repositories": {REPO: "0" * 64}}
        self.assertEqual(daily_ci.report(self.gh, unapproved, NOW)["status"], "unavailable")

    def test_api_errors_never_reach_the_report(self):
        def unavailable(argv):
            return False, "private diagnostic"
        result = daily_ci.report(unavailable, CFG, NOW)
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("private diagnostic", json.dumps(result))

    def test_failed_sonar_reports_only_the_rule_and_path(self):
        self.run_row["conclusion"] = "failure"
        self.jobs[4]["conclusion"] = self.jobs[-1]["conclusion"] = "failure"
        issue = dict(rule="python:S3776", path="scripts/example.py")
        self.artifact = dict(head=HEAD, issues=[dict(issue, message="private diagnostic")])
        result = daily_ci.report(self.gh, CFG, NOW)
        self.assertEqual(result["status"], "failed")
        self.assertIn("sonar", result["failed_jobs"])
        self.assertEqual(result["findings"], [dict(issue, tool="sonar")])

    def test_failed_security_omits_exceptions_and_outdated_advisories(self):
        self.run_row["conclusion"] = "failure"
        self.jobs[2]["conclusion"] = self.jobs[-1]["conclusion"] = "failure"
        advisory = dict(tool="pip-audit", rule="CVE-2026-12345", path="requirements.txt",
                        package="example", version="1.2.3")
        self.artifact = dict(head=HEAD, status="fail", findings=[
            dict(tool="bandit", rule="B603", path="app.py", exception="reviewed", hash="1" * 64),
            dict(advisory, exception=None, hash="2" * 64, detail="private diagnostic")])
        result = daily_ci.report(self.gh, CFG, NOW)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["url"], URL)
        self.assertIn("security", result["failed_jobs"])
        self.assertEqual(result["findings"], [advisory])
        self.assertNotIn("private diagnostic", json.dumps(result))
        self.artifact["head"] = OTHER
        stale = daily_ci.report(self.gh, CFG, NOW)
        self.assertEqual(stale["status"], "failed")
        self.assertEqual(stale["findings"], [])
