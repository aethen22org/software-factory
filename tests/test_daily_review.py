"""Tests for issue #27 §4: the daily review audits repo/runtime drift and counts pending
owner decisions.

No network and no writes to the real Hermes runtime: FACTORY_REPO / HERMES_HOME /
FACTORY_CONFIG / FACTORY_PROGRESS point at the throwaway fixtures from test_sync_runtime.py.
The audit runs sync-runtime.py --check in a child process, so these tests exercise the real
report lines, not a stub.

Run from the repo root: python -m unittest discover -s tests
"""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

try:
    from test_sync_runtime import ROOT, _load, dec, git, make_repo, merge_fixture, run_sync, sync_env
except ImportError:                                  # imported as tests.test_daily_review
    from tests.test_sync_runtime import ROOT, _load, dec, git, make_repo, merge_fixture, run_sync, sync_env

REVIEW_SCRIPT = os.path.join(ROOT, "scripts", "daily-review.py")
REPO = "aethen22org/software-factory"


def _utc():
    return datetime.now(timezone.utc).isoformat()


def run_review(repo, tmp, args=("--hours", "24"), extra_env=None):
    env = sync_env(repo, tmp)
    if extra_env:
        env.update(extra_env)
    p = subprocess.run([sys.executable, REVIEW_SCRIPT, *args], env=env, capture_output=True)
    return p, env


def report(tmp, env):
    path = os.path.join(os.path.dirname(env["FACTORY_PROGRESS"]), "daily-report.json")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def append(progress, event):
    os.makedirs(os.path.dirname(progress), exist_ok=True)
    with open(progress, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")


class DriftAuditReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-review27-")
        self.repo = make_repo(self.tmp)
        self.rt = os.path.join(self.tmp, "hermes", "scripts")

    def test_clean_runtime_reports_drift_none(self):
        run_sync_repo = subprocess.run([sys.executable, os.path.join(ROOT, "scripts",
                                      "sync-runtime.py")], env=sync_env(self.repo, self.tmp),
                                       capture_output=True)
        self.assertEqual(run_sync_repo.returncode, 0, dec(run_sync_repo.stderr))
        append(sync_env(self.repo, self.tmp)["FACTORY_PROGRESS"],
               {"ts": _utc(), "kind": "tick", "actionable": False, "errors": 0})
        p, env = run_review(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        out = dec(p.stdout)
        self.assertIn("drift audit DRIFT none", out)
        self.assertIn("drift pending_owner_decisions=0 files=0", out)
        self.assertEqual(report(self.tmp, env)["drift"],
                         {"pending_user_decisions": 0, "user_config_roots": 0, "user_config_paths": 0, "files": []})

    def test_user_config_lines_are_surfaced_and_counted(self):
        os.makedirs(os.path.join(self.rt, "hooks"), exist_ok=True)
        with open(os.path.join(self.rt, "hooks", "myhook.py"), "wb") as fh:
            fh.write(b"user hook\n")
        env = sync_env(self.repo, self.tmp)
        append(env["FACTORY_PROGRESS"], {"ts": _utc(), "kind": "drift", "item": f"{REPO}#27",
                                         "file": "scripts/hooks/myhook.py",
                                         "repo_state": "absent from origin/main",
                                         "runtime_state": "present (10 bytes)",
                                         "decision": "pending"})
        p, env = run_review(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        out = dec(p.stdout)
        self.assertIn("USER-CONFIG scripts/hooks/myhook.py", out)      # --check lines echoed
        self.assertIn("drift pending_owner_decisions=0 files=1 user_config_roots=1 user_config_paths=1", out)
        d = report(self.tmp, env)["drift"]
        self.assertEqual(d["pending_user_decisions"], 0)
        self.assertEqual(d["files"], ["scripts/hooks/myhook.py"])

    def test_an_answered_decision_stops_counting_as_pending(self):
        env = sync_env(self.repo, self.tmp)
        append(env["FACTORY_PROGRESS"], {"ts": _utc(), "kind": "drift", "item": f"{REPO}#27",
                                         "file": "scripts/hooks/myhook.py",
                                         "decision": "keep-runtime"})
        p, env = run_review(self.repo, self.tmp)
        self.assertIn("drift pending_owner_decisions=0", dec(p.stdout))
        self.assertEqual(report(self.tmp, env)["drift"]["pending_user_decisions"], 0)

    def test_marker_reports_are_surfaced_too(self):
        env = sync_env(self.repo, self.tmp)
        subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "sync-runtime.py")],
                       env=env, capture_output=True)
        marker = os.path.join(self.rt, "factory-config.yaml")
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write("hand-edited\n")
        p, _env = run_review(self.repo, self.tmp)
        self.assertIn("MARKER-DRIFT", dec(p.stdout))

    def test_old_drift_events_outside_the_window_are_not_counted(self):
        env = sync_env(self.repo, self.tmp)
        append(env["FACTORY_PROGRESS"], {"ts": "2020-01-01T00:00:00+00:00", "kind": "drift",
                                         "item": f"{REPO}#1", "file": "scripts/old.py",
                                         "decision": "pending"})
        p, env = run_review(self.repo, self.tmp, ["--hours", "24"])
        self.assertIn("drift pending_owner_decisions=0 files=0", dec(p.stdout))
        self.assertEqual(report(self.tmp, env)["drift"]["files"], [])


class DriftAuditFailureTest(unittest.TestCase):
    """§4: a broken audit is reported, never fatal — the rest of the review must still run."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-review27fail-")
        repo = os.path.join(self.tmp, "not-a-git-repo")
        os.makedirs(repo, exist_ok=True)
        with open(os.path.join(repo, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write("gate_owner: aethen22\ndefault_branch: main\n")
        self.repo = repo

    def test_failed_check_is_reported_and_the_review_still_finishes(self):
        p, env = run_review(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        out = dec(p.stdout)
        self.assertIn("drift audit failed:", out)
        self.assertIn("stages=", out)                                   # the rest of the report ran
        d = report(self.tmp, env)["drift"]
        self.assertTrue(d.get("failed"))
        self.assertEqual(d["pending_user_decisions"], 0)

    def test_missing_sync_script_names_the_install_problem(self):
        """A partial runtime install has no sync-runtime.py beside daily-review.py."""
        d = os.path.join(self.tmp, "runtime")
        os.makedirs(d, exist_ok=True)
        for n in ("daily-review.py", "factory_config.py"):
            Path(d, n).write_bytes(Path(ROOT, "scripts", n).read_bytes())
        with open(os.path.join(d, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write("gate_owner: aethen22\ndefault_branch: main\n")
        env = dict(os.environ, FACTORY_REPO=d, FACTORY_CONFIG=os.path.join(d, "config.yaml"),
                   FACTORY_PROGRESS=os.path.join(self.tmp, "progress.jsonl"),
                   HERMES_HOME=os.path.join(self.tmp, "hermes"))
        p = subprocess.run([sys.executable, os.path.join(d, "daily-review.py"), "--hours", "24"],
                           env=env, capture_output=True)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertIn("drift audit failed: sync-runtime.py not installed", dec(p.stdout))


class LiveDecisionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fsf-daily35-")
        self.addCleanup(tmp.cleanup)
        self.repo = Path(make_repo(tmp.name))
        self.env = sync_env(str(self.repo), tmp.name)
        self.review = _load("daily35", REVIEW_SCRIPT)
        self.review.watched_repos = lambda cfg: ([], [])
        self.review.run = lambda argv: (True, {"total_count": 0, "workflow_runs": []})
        self.home = Path(self.env["HERMES_HOME"])
        self.home.mkdir()
        self.progress = self.env["FACTORY_PROGRESS"]
        self.cfg = self.repo / "config.yaml"
        self.cfg.write_bytes(Path(ROOT, "config.yaml").read_bytes())
        (self.repo / "runtime").mkdir()
        (self.repo / "runtime/hermes-config.fragment.yaml").write_text(
            "agent:\n  reasoning_effort: max\nskills:\n  auto_load: [strata-first]\n")
        (self.repo / "runtime/cron-tick.yaml").write_text("job:\n  name: tick\n")
        merge_fixture(self.repo)

    def run_report(self):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(sys, "argv", [REVIEW_SCRIPT]), \
                contextlib.redirect_stdout(buf):
            self.review.main()
        return buf.getvalue(), report(None, self.env)["drift"]

    def test_live_findings_without_log_and_clean_recheck(self):
        (self.home / "config.yaml").write_text("agent:\n  reasoning_effort: low\n")
        (self.home / "my-file").write_bytes(b"not under a destination")
        out, drift = self.run_report()
        self.assertIn("ASSERT-DRIFT runtime/hermes-config.fragment.yaml", out)
        self.assertIn("ASSERT-TARGET-MISSING runtime/cron-tick.yaml", out)
        self.assertIn("ASSERT-MISSING runtime/cron-daily-review.yaml", out)
        self.assertIn("drift pending_owner_decisions=3 files=3", out)
        self.assertEqual(drift, {"pending_user_decisions": 3, "user_config_roots": 0, "user_config_paths": 0, "files": [
            "runtime/cron-daily-review.yaml", "runtime/cron-tick.yaml", "runtime/hermes-config.fragment.yaml"]})
        (self.home / "cron").mkdir()
        (self.home / "cron/jobs.json").write_text('{"jobs":[{"name":"tick"},{"name":"daily"}]}')
        (self.home / "config.yaml").write_bytes((self.repo / "runtime/hermes-config.fragment.yaml").read_bytes())
        (self.repo / "runtime/cron-daily-review.yaml").write_text("job:\n  name: daily\n")
        merge_fixture(self.repo)
        out, drift = self.run_report()
        self.assertIn("drift pending_owner_decisions=0 files=0", out)
        self.assertEqual(drift, {"pending_user_decisions": 0, "user_config_roots": 0, "user_config_paths": 0, "files": []})

    def test_owner_subtrees_are_informational_and_keep_every_path(self):
        (self.home / "cron").mkdir()
        (self.home / "cron/jobs.json").write_text('{"jobs":[{"name":"tick"}]}')
        (self.home / "config.yaml").write_bytes((self.repo / "runtime/hermes-config.fragment.yaml").read_bytes())
        paths = ["scripts/foo/a.js", "scripts/foo/sub/b b.js", "scripts/bar/c.md"]
        for path in paths:
            (self.home / path).parent.mkdir(parents=True, exist_ok=True)
            (self.home / path).write_text("private content")
        out, drift = self.run_report()
        self.assertEqual(out, self.run_report()[0])
        self.assertEqual(out.count("USER-CONFIG "), 2)
        self.assertIn("USER-CONFIG scripts/foo files=2 example=scripts/foo/a.js", out)
        self.assertNotIn("private content", out)
        self.assertNotIn("USER-PATHS", out)
        self.assertEqual(drift, {"pending_user_decisions": 1, "user_config_roots": 2,
                                 "user_config_paths": 3, "files": sorted(paths + ["runtime/cron-daily-review.yaml"])})
        append(self.progress, {"kind": "drift", "ts": _utc(), "file": "scripts/foo", "decision": "keep-runtime"})
        _, answered = self.run_report()
        self.assertEqual(answered, {**drift, "user_config_roots": 1, "user_config_paths": 1})

    def test_skill_drift_detail_does_not_change_owner_decisions(self):
        name = "skills/factory-review/SKILL.md"
        (self.repo / name).parent.mkdir(parents=True)
        (self.repo / name).write_bytes(b"# Review\n")
        merge_fixture(self.repo)
        p, _ = run_sync(str(self.repo), str(self.repo.parent))
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        hooks = self.home / "scripts/hooks"
        hooks.mkdir()
        for file in ("one.py", "two.py"):
            (hooks / file).write_bytes(b"owner file")
        clean, before = self.run_report()
        self.assertNotIn("DRIFT-DETAIL", clean)
        (self.home / name).write_bytes(b"# Review\nRead-back fields: private fixture text\n")
        out, after = self.run_report()
        audit = out.split("drift audit ", 1)[1].split("drift pending_owner_decisions=", 1)[0]
        self.assertIn(f"DRIFT {name}\nDRIFT-DETAIL {name} +1/-0 Read-back\n", audit)
        self.assertNotIn("private fixture text", out)
        self.assertIn("declared_surface install=15 assert=3", out)
        self.assertIn("drift pending_owner_decisions=3 files=5 user_config_roots=1 user_config_paths=2", out)
        self.assertEqual(after, before)

    def test_counts_declarations_and_separates_install_diagnostics(self):
        out, _ = self.run_report()
        self.assertIn("SURFACE-EMPTY skills/strata-first", out)
        self.assertIn("SURFACE-EMPTY .env.example", out)
        roles = [f"skills/factory-{role}/SKILL.md" for role in ("triage", "spec", "coding", "review", "adversary")]
        for name in (*roles, ".env.example", "skills/strata-first/SKILL.md", "skills/strata-first/scripts/strata.py",
                     "scripts/daily-review.py", "scripts/runtime_surface.py", "scripts/sync-runtime.py",
                     "scripts/factory_config.py", "runtime/cron-daily-review.yaml",
                     "docs/QUALITY-GATES.md", "docs/TOOLSET-INSTALL.md", "requirements-tools.txt",
                     "sonar-project.properties", "docker/sonarqube.yml"):
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_bytes(Path(ROOT, name).read_bytes())
        merge_fixture(self.repo)
        out, drift = self.run_report()
        self.assertEqual(out, self.run_report()[0])
        self.assertIn("declared_surface install=15 assert=3", out)
        self.assertNotIn("SURFACE-EMPTY", out)
        byte_line = next(line for line in out.splitlines() if "DRIFT .env.example" in line)
        for name in git(str(self.repo), "ls-files").splitlines():
            if name != "config.yaml":
                self.assertIn(name, byte_line)
        self.assertEqual(drift["pending_user_decisions"], 3)
        self.cfg.write_text(self.cfg.read_text(encoding="utf-8").replace(
            "{hermes_home}/skills/strata-first", "{hermes_home}/cron"), encoding="utf-8")
        self.assertIn("DESTINATION-PROTECTED skills/strata-first", self.run_report()[0])

    def test_role_attribution_has_provenance_and_preserves_window(self):
        base = {"item": "owner/repo#7", "stage": "coding", "ts": _utc(), "attempt": 2}
        spawn = {**base, "kind": "spawn", "status": "ok", "skills": ["factory-coding", "sql"]}
        append(self.progress, {**spawn, "ts": "2020-01-01T00:00:00+00:00"})
        append(self.progress, {**spawn, "item": "other", "skills": ["other"]})
        append(self.progress, {**spawn, "status": "fail", "skills": ["failed"]})
        stage = {**base, "kind": "stage", "status": "fail", "duration_s": 12, "error": "test failed"}
        for n in range(1, 7):
            append(self.progress, {**stage, "attempt": n})
        for s in ("review", "review-recheck", "legacy"):
            append(self.progress, {**stage, "stage": s})
        append(self.progress, {**stage, "ts": "2020-01-01T00:00:00+00:00"})
        out, _ = self.run_report()
        data = report(None, self.env)
        self.assertEqual(data["stages"], 9)
        self.assertEqual(data["health"]["coding"]["avg_s"], 12)
        roles = data["health"]["coding"]["skills"]
        self.assertEqual(roles, data["stall_evidence"][0]["skills"])
        self.assertEqual(roles, data["top_errors"][0]["skills"][:2])
        self.assertEqual(roles[0]["source"], "candidate")
        self.assertEqual(roles[0]["count"], 5)
        self.assertEqual(roles[1]["paths"], ["skills/factory-coding/SKILL.md", "skills/sql/SKILL.md"])
        for s in ("review", "review-recheck"):
            self.assertIn(f"{s} candidate x1 skills/factory-review/SKILL.md", out)
        self.assertIn("legacy unknown", out)
        for prefix in ("stage coding", "CHOKEPOINT:stalled", "error x9"):
            row = next(line for line in out.splitlines() if line.startswith(prefix))
            self.assertIn("observed x1 skills/factory-coding/SKILL.md,skills/sql/SKILL.md", row)
        self.assertEqual(out, self.run_report()[0])

    def test_bad_elapsed_times_do_not_distort_daily_health(self):
        samples = (12, "18", 1798343913, "NaN", "inf", "unknown", -1, True, None)
        for value in samples:
            append(self.progress, {"kind": "stage", "stage": "coding", "ts": _utc(),
                                   "status": "ok", "duration_s": value})
        out, _ = self.run_report()
        health = report(None, self.env)["health"]["coding"]
        self.assertEqual(health["n"], len(samples))
        self.assertEqual(health["avg_s"], 15)
        self.assertNotIn("CHOKEPOINT:slow", out)

    def test_worker_summaries_recover_slow_runs_without_counting_extra_stages(self):
        # The two zero-duration results from #53, each followed by its scanner measurement.
        runs = (("coding", "blocked", 13776.0), ("adversary", "fail", 18261.0))
        for stage, status, seconds in runs:
            key = {"ts": _utc(), "item": f"{REPO}#53", "stage": stage, "attempt": 1}
            append(self.progress, {**key, "kind": "stage", "status": status, "duration_s": 0, "worker": "codex"})
            append(self.progress, {**key, "kind": "worker-summary", "duration_s": seconds})

        out, _ = self.run_report()
        self.assertEqual(out, self.run_report()[0])
        data = report(None, self.env)
        self.assertEqual(data["stages"], len(runs))
        self.assertIn("ticks=0 stages=2\n", out)
        for stage, status, seconds in runs:
            health = data["health"][stage]
            self.assertEqual((health["n"], health["fail"], health["escalated"]), (1, int(status == "fail"), 0))
            self.assertEqual(health["avg_s"], seconds)
            line = next(s for s in out.splitlines() if s.startswith(f"stage {stage} "))
            self.assertIn(f"avg_s={seconds:.0f} workers={{'codex': 1}}", line)
            self.assertIn("CHOKEPOINT:slow", line)

    def test_first_usable_summary_for_exact_attempt_can_cross_window_boundary(self):
        key = {"ts": _utc(), "item": f"{REPO}#53", "stage": "coding", "attempt": 1}
        append(self.progress, {**key, "kind": "stage", "status": "ok", "duration_s": 0})
        summary = {**key, "kind": "worker-summary", "duration_s": 90}
        for mismatch in ({"attempt": 2}, {"stage": "review"}, {"item": key["item"].upper()},
                         {"attempt": True}, {"attempt": 1.0}, {"duration_s": 0}, {"duration_s": 86401}):
            append(self.progress, {**summary, **mismatch})
        append(self.progress, {**summary, "ts": "2020-01-01T00:00:00Z", "duration_s": 13776.0})
        append(self.progress, summary)

        out, _ = self.run_report()
        self.assertEqual(report(None, self.env)["health"]["coding"]["avg_s"], 13776.0)
        self.assertIn("stage coding n=1 fail=0 escalated=0 avg_s=13776 workers={'none': 1} CHOKEPOINT:slow", out)

    def test_untimed_results_do_not_dilute_reported_or_recovered_seconds(self):
        base = {"ts": _utc(), "item": f"{REPO}#53", "stage": "coding"}
        stage = {**base, "kind": "stage", "status": "ok"}
        summary = {**base, "kind": "worker-summary"}
        append(self.progress, {**stage, "attempt": 1, "duration_s": "12"})
        append(self.progress, {**summary, "attempt": 1, "duration_s": 300})
        append(self.progress, {**stage, "attempt": 2, "duration_s": 0})
        append(self.progress, {**stage, "attempt": 3, "status": "escalated", "duration_s": 1798343913})
        append(self.progress, {**summary, "attempt": 3, "duration_s": 18})
        append(self.progress, {**stage, "attempt": 4})
        append(self.progress, {**summary, "attempt": 4, "duration_s": 30})
        append(self.progress, {**stage, "attempt": 5})
        append(self.progress, {**summary, "attempt": 5, "duration_s": 1798343913})

        out, _ = self.run_report()
        self.assertIn("stage coding n=5 fail=0 escalated=1 avg_s=20", out)
        self.assertEqual(report(None, self.env)["health"]["coding"]["avg_s"], (12 + 18 + 30) / 3)

    def test_skipped_and_non_integer_attempts_never_borrow_timing(self):
        base = {"ts": _utc(), "item": f"{REPO}#53", "stage": "review"}
        stage = {**base, "kind": "stage", "status": "ok", "duration_s": 0}
        summary = {**base, "kind": "worker-summary", "duration_s": 900}
        append(self.progress, {**stage, "attempt": 1, "status": "skipped"})
        append(self.progress, {**summary, "attempt": 1})
        for fields in ({}, {"attempt": "1"}, {"attempt": True}, {"attempt": 1.0}):
            append(self.progress, {**stage, **fields})
            append(self.progress, {**summary, **fields})

        out, _ = self.run_report()
        self.assertIn("stage review n=5 fail=0 escalated=0 avg_s=0", out)
        self.assertEqual(report(None, self.env)["health"]["review"]["avg_s"], 0)

    def test_daily_output_and_report_show_missing_ci_even_with_no_stage_events(self):
        output, _ = self.run_report()
        ci = report(None, self.env)["main_ci"]
        self.assertEqual(ci["status"], "missing")
        self.assertIn("main_ci " + json.dumps(ci, sort_keys=True), output)
        self.review.run = lambda argv: (False, "sensitive network error")
        output, _ = self.run_report()
        self.assertEqual(report(None, self.env)["main_ci"]["status"], "unavailable")
        self.assertNotIn("sensitive network error", output)

    def test_only_the_scheduled_job_applies_retention_automatically(self):
        append(self.progress, {"kind": "tick", "ts": "2020-01-01T00:00:00+00:00"})
        self.run_report()
        progress = Path(self.progress)
        self.assertIn("2020-", progress.read_text())
        job = self.review.parse_config(Path(ROOT, "runtime/cron-daily-review.yaml"))["job"]
        # Exercise the installed job inside the throwaway fixture. The real worker
        # checkout must never qualify as a daily cleanup principal.
        scripts = self.home / "scripts"
        scripts.mkdir()
        for source in Path(ROOT, "scripts").glob("*.py"):
            (scripts / source.name).write_bytes(source.read_bytes())
        script = scripts / job["script"]
        env = dict(self.env, PATH=str(self.home))
        for key in ("FACTORY_DAILY", "FACTORY_ORCHESTRATOR", "FACTORY_STAGE_WORKER"):
            env.pop(key, None)
        result = subprocess.run([sys.executable, script], cwd=self.repo, env=env, capture_output=True)
        self.assertEqual(result.returncode, 0, dec(result.stderr))
        self.assertIn("cleanup mode=apply", dec(result.stdout))
        self.assertEqual(json.loads(progress.read_text())["kind"], "cleanup")
        self.assertTrue(progress.with_name("daily-report.json").is_file())

    def test_failed_report_publish_preserves_cleanup_inputs(self):
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(sys, "argv", [REVIEW_SCRIPT, "--cleanup", "apply"]), \
                mock.patch.object(self.review.file_hygiene, "authorized", return_value=True), \
                mock.patch.object(self.review.factory_config, "save_json", side_effect=PermissionError), \
                mock.patch.object(self.review.file_hygiene, "plan") as cleanup, \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(PermissionError):
            self.review.main()
        cleanup.assert_not_called()

    def test_daily_job_only_proposes_reviewed_edits(self):
        prompt = self.review.parse_config(Path(ROOT, "runtime/cron-daily-review.yaml"))["job"]["prompt"]
        for token in ("skills/<name>/SKILL.md", "observed counts", "sanitized error", "how to test",
                      "skip duplicates", "AT MOST THREE", "factory:queued", "--kind proposal",
                      "never edit live skills", "grant approval", "proposed instruction change"):
            self.assertIn(token, prompt)
        self.assertNotIn("git push", prompt)

    def test_count_once_honor_answers_expiry_and_failed_check(self):
        (self.home / "config.yaml").write_text("agent:\n  reasoning_effort: low\n")
        (self.home / "scripts").mkdir()
        (self.home / "scripts/owner notes.txt").write_bytes(b"mine")
        for file in ("runtime/hermes-config.fragment.yaml", "runtime/cron-tick.yaml",
                     "scripts/owner notes.txt", "scripts/log-only"):
            for decision in ("pending", "pending", "keep-runtime"):
                append(self.progress, {"kind": "drift", "ts": _utc(), "file": file, "decision": decision})
        append(self.progress, {"kind": "drift", "ts": "2020-01-01T00:00:00+00:00", "file": "old"})
        append(self.progress, {"kind": "drift", "ts": _utc(), "file": "scripts/log-only"})
        out, drift = self.run_report()
        self.assertIn("drift pending_owner_decisions=1 files=5 user_config_roots=1 user_config_paths=1", out)
        self.assertNotIn("old", drift["files"])
        with mock.patch.object(self.review.subprocess, "run", side_effect=OSError("failed child")):
            out, drift = self.run_report()
        self.assertIn("drift audit failed", out)
        self.assertIn("label_bootstrap repos=", out)
        self.assertEqual(drift["pending_user_decisions"], 0)
        self.assertEqual(drift["user_config_paths"], 1)
        self.assertIn("failed child", drift["failed"])


class SurfaceConfigTest(unittest.TestCase):
    """§1 through the config layer: sync_surface is data, and factory_config owns the fallback."""

    def _load(self):
        spec = importlib.util.spec_from_file_location(
            "factory_config_surface", os.path.join(ROOT, "scripts", "factory_config.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_declared_surface_is_sorted(self):
        mod = self._load()
        self.assertEqual(mod.sync_surface({"sync_surface": {"scripts": "runtime_scripts",
                                                            "skills/software-factory": "skill_dir",
                                                            "routines": "runtime_scripts"}}),
                         [("routines", "runtime_scripts"), ("scripts", "runtime_scripts"),
                          ("skills/software-factory", "skill_dir")])

    def test_empty_or_missing_surface_falls_back(self):
        mod = self._load()
        self.assertEqual(mod.sync_surface({}), mod.DEFAULT_SYNC_SURFACE)
        self.assertEqual(mod.sync_surface({"sync_surface": {}}), mod.DEFAULT_SYNC_SURFACE)
        self.assertEqual(mod.sync_surface(None), mod.DEFAULT_SYNC_SURFACE)


if __name__ == "__main__":
    unittest.main()
