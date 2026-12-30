"""Exercise the caller generator without changing a real repository."""
import base64
import contextlib
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    import quality_workflow as workflow
finally:
    sys.path.pop(0)

PIN = "a" * 40
NEXT = "b" * 40


class QualityWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.repo / ".git").mkdir()
        self.target = self.repo / workflow.WORKFLOW

    def run_cli(self, *args, pin=PIN):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            workflow.main(["--pin", pin, "--repo-path", str(self.repo), *args])
        return output.getvalue().strip()

    def test_preview_has_only_the_pinned_read_only_caller(self):
        output = io.TextIOWrapper(io.BytesIO())
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()) as digest:
            workflow.main(["--pin", PIN])
        raw = output.buffer.getvalue()
        self.assertEqual(raw, workflow.render(PIN))
        self.assertEqual(digest.getvalue().strip(), hashlib.sha256(raw).hexdigest())
        self.assertIn(b"on:\n  pull_request:\n    branches: [main]\n", raw)
        self.assertIn(b"permissions:\n  contents: read\njobs:\n  quality:\n", raw)
        self.assertIn(b"if: github.event.pull_request.head.repo.full_name == github.repository\n", raw)
        self.assertIn(b"uses: aethen22org/software-factory/.github/workflows/shared-quality.yml@" + PIN.encode(), raw)
        self.assertNotIn(b"secrets", raw)

    def test_create_check_and_upgrade_emit_the_exact_approved_hash(self):
        digest = self.run_cli()
        sibling = self.target.with_name("release.yml")
        sibling.write_bytes(b"name: Release\r\n")
        self.assertEqual(self.run_cli(), digest)
        self.assertEqual(self.run_cli("--check"), digest)
        self.assertNotIn(b"\r", self.target.read_bytes())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_cli("--previous-pin", "c" * 40, pin=NEXT)
        self.assertEqual(self.target.read_bytes(), workflow.render(PIN))
        upgraded = self.run_cli("--previous-pin", PIN, pin=NEXT)
        self.assertNotEqual(upgraded, digest)
        self.assertEqual(self.run_cli("--previous-pin", PIN, pin=NEXT), upgraded)
        self.assertEqual(self.run_cli("--check", pin=NEXT), upgraded)
        self.assertEqual(sibling.read_bytes(), b"name: Release\r\n")
        updated = self.target.read_bytes()
        self.assertEqual(updated, workflow.render(NEXT))
        content = {"path": workflow.WORKFLOW.as_posix(), "type": "file",
                   "encoding": "base64", "content": base64.b64encode(updated).decode()}
        workflow.factory_config.verify_ci_workflow(content, upgraded)
        with self.assertRaises(ValueError):
            workflow.factory_config.verify_ci_workflow(content, digest)

    def test_check_and_bad_upgrades_leave_existing_or_missing_files_untouched(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_cli("--check")
        self.assertFalse(self.target.parent.exists())
        self.run_cli("--base", "release/1.0")
        custom = self.target.read_bytes()
        self.assertIn(b"branches: ['release/1.0']", custom)
        for raw in (custom, b"name: hand-written\n", workflow.render(PIN) + b"# local changes\n"):
            self.target.write_bytes(raw)
            for mode in ([], ["--check"], ["--previous-pin", PIN]):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    self.run_cli(*mode, pin=NEXT)
                self.assertEqual(self.target.read_bytes(), raw)

    def test_reject_unsafe_branches_pins_and_linked_workflows(self):
        for base in ("main]\npermissions: write-all", "**", "main//dev", "x..y", "x.lock", ""):
            with self.assertRaises(ValueError):
                workflow.render(PIN, base)
        for pin in ("main", "0" * 40, "A" * 40, PIN[:12], PIN + "\n"):
            with self.assertRaises(ValueError):
                workflow.render(pin)
        self.run_cli()
        copy = self.repo / "linked"
        copy.hardlink_to(self.target)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_cli("--previous-pin", PIN, pin=NEXT)
        self.assertEqual(copy.read_bytes(), workflow.render(PIN))
