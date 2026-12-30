"""Offline contract between the uncredentialed test job and the Sonar job."""
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    import quality_build as build
    import quality_sonar as sonar
finally:
    sys.path.pop(0)

HEAD = "a" * 40
REPORT = "coverage.xml"
XML = ('<coverage lines-covered="1" lines-valid="1"><sources><source>.</source></sources>'
       '<packages><package><classes><class filename="app.py"><lines><line number="1" hits="1"/>'
       '</lines></class></classes></package></packages></coverage>')


class CoverageJobTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo, self.out, self.tree = root / "repo", root / "artifacts", root / "analysis"
        for folder in (self.repo, self.tree):
            folder.mkdir()
            (folder / "app.py").write_text("value = 1\n")
        self.enterContext(patch.dict(os.environ, FACTORY_COVERAGE_DIR=str(self.out)))
        self.console = self.enterContext(patch.object(sys, "stdout", new_callable=io.StringIO))
        self.git = self.enterContext(patch.object(build, "git"))

    def test_python_without_tests_package_maps_to_clean_checkout(self):
        self.git.side_effect = [HEAD, "app.py\0tests/test_app.py\0", HEAD, ""]
        (self.repo / "tests").mkdir()
        (self.repo / REPORT).write_text(XML)
        result = subprocess.CompletedProcess([], 0, stderr="private output\nRan 1 test in 0.1s\n")
        with patch.object(build, "run", return_value=result) as run:
            build.build(self.repo, self.out, HEAD)
        discovery = run.call_args_list[0].args[0]
        self.assertIn("discover", discovery)
        self.assertNotIn("-t", discovery)
        self.assertIn("--omit=tests/*", run.call_args.args[0])
        self.assertIn("Ran 1 test", self.console.getvalue())
        self.assertNotIn("private output", self.console.getvalue())
        paths, hits = sonar.ci_reports(self.repo, self.tree, 80, {"app.py"}, HEAD)
        self.assertEqual(paths, {"python": [REPORT]})
        self.assertEqual(hits, {"app.py"})

    def test_sonar_classifies_tests_without_project_properties(self):
        (self.tree / "tests").mkdir()
        cfg = {"sonar_token_env": "SONAR_TOKEN", "sonar_url": "http://127.0.0.1:9000",
               "max_issues": 0, "duplication_max": 3, "coverage_min": 80}
        with patch.object(sonar, "Server"), patch.object(sonar, "execute") as execute, \
                patch.dict(os.environ, SONAR_TOKEN="fixture"):
            sonar.analyze(self.tree, HEAD, cfg, ["python"], tracked=["app.py", "tests/test_app.py"])
        options = execute.call_args.args[6]
        self.assertIn("-Dsonar.sources=.", options)
        self.assertIn("-Dsonar.tests=tests", options)
        self.assertIn("-Dsonar.exclusions=tests/**/*.py,**/*_test.go", options)

    def test_workflow_only_still_proves_the_revision(self):
        self.git.side_effect = [HEAD, ".github/workflows/quality.yml\0", HEAD, ""]
        with patch.object(build, "run") as run:
            build.build(self.repo, self.out, HEAD)
        run.assert_not_called()
        self.assertEqual((self.out / "revision").read_text(), HEAD)
        self.assertEqual(sonar.ci_reports(self.repo, self.tree, 80, {"ci.yml"}, HEAD), ({}, set()))

    def test_wrong_revision_or_changed_checkout_cannot_stamp_artifacts(self):
        self.git.return_value = "b" * 40
        with self.assertRaisesRegex(RuntimeError, "event head"):
            build.build(self.repo, self.out, HEAD)
        self.assertFalse(self.out.exists())
        self.git.side_effect = [HEAD, "ci.yml\0", HEAD, " M ci.yml"]
        with self.assertRaisesRegex(RuntimeError, "checkout changed"):
            build.build(self.repo, self.out, HEAD)
        self.assertFalse((self.out / "revision").exists())

    def test_tracked_unsafe_or_low_coverage_output_cannot_be_published(self):
        (self.repo / REPORT).write_text(XML)
        cases = [("app.py\0coverage.xml\0", 100, REPORT, "invalid generated"),
                 ("app.py\0", 100, "../repo/coverage.xml", "invalid generated"),
                 ("app.py\0", 79.99, REPORT, "coverage below")]
        for i, (files, value, path, reason) in enumerate(cases):
            self.git.side_effect = [HEAD, files]
            output = self.out / str(i)
            with patch.object(build.quality_coverage, "measure", return_value=(value, [path])):
                with self.assertRaisesRegex(RuntimeError, reason):
                    build.build(self.repo, output, HEAD)
            self.assertFalse((output / "revision").exists())

    def test_sonar_rechecks_revision_and_coverage_and_never_overwrites_a_tracked_report(self):
        self.out.mkdir()
        (self.out / "revision").write_text(HEAD)
        (self.out / REPORT).write_text('<coverage lines-covered="7" lines-valid="10"/>')
        stale = "b" * 40
        with self.assertRaisesRegex(RuntimeError, "revision mismatch"):
            sonar.ci_reports(self.repo, self.tree, 80, {"app.py"}, stale)
        with self.assertRaisesRegex(RuntimeError, "coverage below"):
            sonar.ci_reports(self.repo, self.tree, 80, {"app.py"}, HEAD)
        tracked = self.tree / REPORT
        tracked.write_text("tracked")
        with self.assertRaises(FileExistsError):
            sonar.ci_reports(self.repo, self.tree, 80, {"app.py", REPORT}, HEAD)
        self.assertEqual(tracked.read_text(), "tracked")
