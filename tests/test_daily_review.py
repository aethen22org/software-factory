"""Tests for issue #27 §4: the daily review audits repo/runtime drift and counts pending
owner decisions.

No network and no writes to the real Hermes runtime: FACTORY_REPO / HERMES_HOME /
FACTORY_CONFIG / FACTORY_PROGRESS point at the throwaway fixtures from test_sync_runtime.py.
The audit runs sync-runtime.py --check in a child process, so these tests exercise the real
report lines, not a stub.

Run from the repo root: python -m unittest discover -s tests
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone

try:
    from test_sync_runtime import ROOT, dec, git, make_repo, sync_env
except ImportError:                                  # imported as tests.test_daily_review
    from tests.test_sync_runtime import ROOT, dec, git, make_repo, sync_env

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
                         {"pending_user_decisions": 0, "files": []})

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
        self.assertIn("drift pending_owner_decisions=1 files=1", out)
        d = report(self.tmp, env)["drift"]
        self.assertEqual(d["pending_user_decisions"], 1)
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
            subprocess.run(["cp", os.path.join(ROOT, "scripts", n), os.path.join(d, n)],
                           capture_output=True)
        with open(os.path.join(d, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write("gate_owner: aethen22\ndefault_branch: main\n")
        env = dict(os.environ, FACTORY_REPO=d, FACTORY_CONFIG=os.path.join(d, "config.yaml"),
                   FACTORY_PROGRESS=os.path.join(self.tmp, "progress.jsonl"),
                   HERMES_HOME=os.path.join(self.tmp, "hermes"))
        p = subprocess.run([sys.executable, os.path.join(d, "daily-review.py"), "--hours", "24"],
                           env=env, capture_output=True)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertIn("drift audit failed: sync-runtime.py not installed", dec(p.stdout))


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
