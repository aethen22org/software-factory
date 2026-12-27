"""Tests for #45 S4: the spec comment is the delivery/revision proof, specs are local-only,
and prompt run data names the comment instead of a remote repo path.

Run from the repo root: python -m unittest discover -s tests
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

try:
    from test_sync_runtime import ROOT, _load
except ImportError:                                  # imported as tests.test_spec_local_only
    from tests.test_sync_runtime import ROOT, _load

scan = _load("factory_scan", os.path.join(ROOT, "scripts", "factory-scan.py"))
REPO = "aethen22org/software-factory"
NUM = 45
BOT = "<!-- factory-bot -->"
OWNER = {"login": "Aethen22"}          # F20: proof needs the configured pipeline author
FOREIGN = {"login": "Someoneelse"}
# F16: the comment carries the pasted spec, so a report body must be substantive (>25 words).
PAYLOAD = ("## Scope\nThe pipeline logs every stage, keeps the job log and the specs local-only, "
           "and purges retained runs after the configured days.\n## Acceptance criteria\nTests cover dry and apply, "
           "refusal, retention, the enriched worker line and the daily cleanup gates.")


def iso(hours_ago=0.0):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def local_draft(test, text=PAYLOAD):
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    draft = Path(tmp.name, "docs/specs/issue-45.md")
    draft.parent.mkdir(parents=True)
    draft.write_text(text, encoding="utf-8")
    return tmp.name


class ReportContractTest(unittest.TestCase):
    def test_heading_naming_the_item_proves_delivery(self):
        body = f"Spec #{NUM} delivered (local-only, full text below)\n\n# Spec body and tests\n{PAYLOAD}\n{BOT}"
        self.assertTrue(scan._revision_report(body, "spec", NUM))

    def test_heading_naming_a_different_item_is_not_proof(self):
        self.assertFalse(scan._revision_report(f"Spec #40 delivered\n{PAYLOAD}\n{BOT}", "spec", NUM))

    def test_links_and_hidden_text_are_not_the_pasted_artifact(self):
        for stub in ("See docs/specs/issue-45.md", "https://github.com/x/y/issues/45",
                     "<!-- only a comment -->"):
            self.assertFalse(scan._revision_report(f"Spec #45 delivered\n{stub}\n{BOT}", "spec", NUM))

    def test_negation_and_in_progress_wording_stay_rejected(self):
        self.assertFalse(scan._revision_report(f"Spec revision started; no changes yet.\n{PAYLOAD}\n{BOT}",
                                              "spec", NUM))
        self.assertFalse(scan._revision_report(f"Spec #{NUM}: not delivered\n{PAYLOAD}\n{BOT}",
                                              "spec", NUM))
        self.assertFalse(scan._revision_report(f"Spec #{NUM} blocked\n{PAYLOAD}\n{BOT}", "spec", NUM))

    def test_pointer_and_status_alone_is_not_the_artifact(self):
        """F16: a path or link mention with no pasted spec is never delivery, even with
        descriptive prose around it."""
        pointer = f"[docs/specs/issue-{NUM}.md](https://github.com/x/y/commit/abc)\n{BOT}"
        self.assertFalse(scan._revision_report(pointer, "spec", NUM))
        link_only = (f"Spec #{NUM} delivered\nRead the full specification at "
                     f"[docs/specs/issue-{NUM}.md](https://github.com/x/y/blob/main).\n{BOT}")
        self.assertFalse(scan._revision_report(link_only, "spec", NUM))
        three_words = f"Spec #{NUM} delivered\nsee the file here\n{BOT}"
        self.assertFalse(scan._revision_report(three_words, "spec", NUM))
        pasted = f"Spec #{NUM} delivered\ndocs/specs/issue-{NUM}.md\n{PAYLOAD}\n{BOT}"
        self.assertTrue(scan._revision_report(pasted, "spec", NUM))


class ReviseProofTest(unittest.TestCase):
    def test_comment_proof_after_the_run(self):
        entry = {"stage": "spec", "run_started_at": iso(1), "branch": "factory-software-factory-45",
                 "spec_local": True, "revise_signal_id": "c1", "worktree": local_draft(self)}
        comments = [{"id": "c2", "created_at": iso(0.5), "user": OWNER,
                     "body": f"Spec #{NUM} revised\n{PAYLOAD}\n{BOT}"}]
        self.assertTrue(scan.revise_delivered(REPO, NUM, "spec", [], entry, comments))

    def test_a_foreign_authors_matching_report_is_not_proof(self):
        """F20: the marker is not an identity check. Another account cannot prove delivery."""
        entry = {"stage": "spec", "run_started_at": iso(1), "branch": "b", "spec_local": True,
                 "revise_signal_id": "c1"}
        comments = [{"id": "c2", "created_at": iso(0.5), "user": FOREIGN,
                     "body": f"Spec #{NUM} revised\n{PAYLOAD}\n{BOT}"}]
        self.assertFalse(scan.revise_delivered(REPO, NUM, "spec", [], entry, comments))
        coding = {"stage": "coding", "run_started_at": iso(1), "branch": "b"}
        self.assertFalse(scan.revise_delivered(REPO, NUM, "coding", [], coding, comments))
        no_author = [{"id": "c3", "created_at": iso(0.5),
                      "body": f"Coding delivered\n{PAYLOAD}\n{BOT}"}]      # no author at all
        self.assertFalse(scan.revise_delivered(REPO, NUM, "coding", [], coding, no_author))

    def test_negation_comment_is_a_complete_miss(self):
        entry = {"stage": "spec", "run_started_at": iso(1), "branch": "b", "spec_local": True,
                 "revise_signal_id": "c1"}
        comments = [{"id": "c2", "created_at": iso(0.5), "user": OWNER,
                     "body": f"Spec revision started; no changes yet.\n{PAYLOAD}\n{BOT}"}]
        self.assertFalse(scan.revise_delivered(REPO, NUM, "spec", [], entry, comments))

    def test_legacy_commit_proof_still_works_for_an_older_item(self):
        entry = {"stage": "spec", "run_started_at": iso(1), "branch": "b", "revise_signal_id": "c1"}
        rows = [{"sha": "a" * 40, "commit": {"committer": {"date": iso(0.5)}}}]
        with mock.patch.object(scan, "_api_rows", lambda path: rows):
            self.assertTrue(scan.revise_delivered(REPO, NUM, "spec", [], entry, []))

    def test_unreadable_evidence_is_never_proof(self):
        entry = {"stage": "spec", "run_started_at": iso(1), "branch": "b"}
        with mock.patch.object(scan, "_api_rows", lambda path: None):
            self.assertIsNone(scan.revise_delivered(REPO, NUM, "spec", [], entry, []))


class DeliveryRecordsTheArtifactTest(unittest.TestCase):
    def test_missing_draft_or_link_labels_cannot_prove_a_local_delivery(self):
        words = "A long and descriptive label naming every proposed change and expected outcome " * 3
        for link in (f"[{words}](https://example.org/spec)", f"[{words}][details]",
                     f"[[Scope] {words}](https://example.org/spec)",
                     f'<a href="https://example.org/spec">{words}</a>'):
            for scope, criteria in ((link, words), (words, link), (link, link)):
                payload = f"## Scope\n{scope}\n## Acceptance criteria\n{criteria}"
                tree = local_draft(self, payload)
                body = f"Spec #45 delivered\n{payload}\n{BOT}"
                self.assertFalse(scan._revision_report(body, "spec", NUM, local=True))
                check = subprocess.run([sys.executable, scan.__file__, "--verify-spec", "45"], cwd=tree,
                                       input=body.encode(), capture_output=True)
                self.assertEqual(check.returncode, 1, check.stderr)
        row = {"id": 71, "created_at": iso(.5), "user": OWNER, "body": f"Spec #45 revised\n{PAYLOAD}\n{BOT}"}
        entry = {"stage": "spec", "run_started_at": iso(1), "spec_local": True}
        with mock.patch.object(scan, "_api_rows", return_value=[row]):
            self.assertFalse(scan.stage_delivered({}, REPO, NUM, "spec", [], entry))
            self.assertFalse(scan.revise_delivered(REPO, NUM, "spec", [], entry, [row]))
            self.assertFalse(scan.rerun_delivered({}, REPO, NUM, "spec", [], entry))
            self.assertNotIn("spec_comment", entry)

    def test_github_stdout_is_utf8_regardless_of_console_and_invalid_bytes_fail_closed(self):
        payload = PAYLOAD + "\ncafé — “verified”"
        tree = local_draft(self, payload)
        entry = {"stage": "spec", "run_started_at": iso(1), "spec_local": True, "worktree": tree}
        row = {"id": 72, "created_at": iso(.5), "user": OWNER, "body": f"Spec #45 delivered\n{payload}\n{BOT}"}
        output = Path(tree, "response.json")
        # Exercise the real child stdout pipe. Only substitute the gh executable.
        child = Path(tree, "emit.py")
        child.write_text("import sys\nsys.stdout.buffer.write(open(sys.argv[1], 'rb').read())\n", encoding="utf-8")
        run = scan.run
        with mock.patch.object(scan, "run", lambda *a, **kw: run([sys.executable, str(child), str(output)])):
            for data, expected in ((json.dumps([row], ensure_ascii=False).encode(), True),
                                   (json.dumps([row], ensure_ascii=False).encode().replace(b'caf', b'\xff'), False)):
                output.write_bytes(data)
                entry.pop("spec_comment", None)
                self.assertIs(scan.stage_delivered({}, REPO, NUM, "spec", [], entry), expected)
                self.assertEqual("spec_comment" in entry, expected)
                if not expected:
                    self.assertIsNone(scan._api_rows("test"))

    def test_collection_revision_and_rerun_require_the_same_fresh_report(self):
        entry = {"stage": "spec", "run_started_at": iso(1), "spec_local": True, "worktree": local_draft(self)}
        for heading in ("Spec #45 question", "Spec #45 failed", "Spec #4 delivered",
                        "Spec #45 discussion", "Spec delivered", "Spec #45 revised later",
                        "[Read the spec](docs/specs/issue-45.md)",
                        "Factory coding: unrelated", "Spec ready", "Spec #45 delivered?"):
            rows = [{"id": 1, "created_at": iso(.5), "user": OWNER,
                     "body": f"{heading}\n{PAYLOAD}\n{BOT}"},
                    {"id": 2, "created_at": iso(.4), "user": OWNER,
                     "body": f"Spec #45 delivered\n{BOT}"},                     # pointer only
                    {"id": 3, "created_at": iso(2), "user": OWNER,
                     "body": f"Spec #45 revised\nOld full spec\n{BOT}"}]        # too short
            with self.subTest(heading=heading), mock.patch.object(scan, "gh_json_pages", return_value=(True, rows)):
                self.assertFalse(scan.stage_delivered({}, REPO, NUM, "spec", [], entry))
                self.assertFalse(scan.revise_delivered(REPO, NUM, "spec", [], entry, rows))
                self.assertFalse(scan.rerun_delivered({}, REPO, NUM, "spec", [], entry))
                self.assertNotIn("spec_comment", entry)
        with mock.patch.object(scan, "gh_json_pages", return_value=(False, "offline")):
            self.assertFalse(scan.stage_delivered({}, REPO, NUM, "spec", [], entry))
            self.assertIsNone(scan.rerun_delivered({}, REPO, NUM, "spec", [], entry))

    def test_link_prose_and_incomplete_readback_fail_all_local_proofs(self):
        with tempfile.TemporaryDirectory() as tree:
            draft = Path(tree, "docs/specs/issue-45.md")
            draft.parent.mkdir(parents=True)
            draft.write_text(PAYLOAD + "\nFinal decision: retain all active work.\n", encoding="utf-8")
            entry = {"stage": "spec", "run_started_at": iso(1), "spec_local": True, "worktree": tree}
            pointer = ("Read the full specification and acceptance tests in the document at "
                       "https://example.org/spec and follow that link to find the full details, "
                       "behavior and boundaries that are not pasted in this comment.")
            for payload, expected in ((pointer, False), (PAYLOAD, False),
                                      (draft.read_text(encoding="utf-8"), True)):
                body = f"Spec #45 delivered\n\n{payload}\n{BOT}\n"
                rows = [{"body": body, "id": 77, "created_at": iso(.5), "user": OWNER}]
                with mock.patch.object(scan, "_api_rows", return_value=rows):
                    self.assertIs(scan.stage_delivered({}, REPO, NUM, "spec", [], entry), expected)
                    self.assertIs(scan.revise_delivered(REPO, NUM, "spec", [], entry, rows), expected)
                    self.assertIs(scan.rerun_delivered({}, REPO, NUM, "spec", [], entry), expected)
                result = subprocess.run([sys.executable, scan.__file__, "--verify-spec", "45"], cwd=tree,
                                        input=body.replace("\n", "\r\n").encode(), capture_output=True)
                self.assertEqual(result.returncode, 0 if expected else 1, result.stderr)

    def test_spec_comment_id_is_stored_for_the_next_stage(self):
        entry = {"run_started_at": iso(1), "spec_local": True,
                 "worktree": local_draft(self, "Test the new scope against docs/specs/issue-12.md.\n" + PAYLOAD)}
        comments = [{"id": "IC_122", "created_at": iso(0.8), "user": OWNER,
                     "body": f"Spec #{NUM} delivered\n{PAYLOAD}\n{BOT}"},
                    {"id": "IC_123", "created_at": iso(0.5), "user": OWNER,
                     "body": f"Spec #{NUM} revised\nTest the new scope against "
                             f"docs/specs/issue-12.md.\n{PAYLOAD}\n{BOT}"},
                    {"id": "IC_124", "created_at": iso(0.1), "user": OWNER,
                     "body": f"Spec #{NUM} question\nA later unrelated comment\n{BOT}"},
                    {"id": "IC_125", "created_at": iso(0.05), "user": FOREIGN,   # F20: skipped
                     "body": f"Spec #{NUM} delivered\n{PAYLOAD}\n{BOT}"}]
        with mock.patch.object(scan, "gh_json_pages", lambda args, **kw: (True, comments)):
            self.assertTrue(scan.stage_delivered({}, REPO, NUM, "spec", [], entry))
        self.assertEqual(entry["spec_comment"], f"{REPO}#{NUM}#issuecomment-IC_123")


class PromptDataTest(unittest.TestCase):
    TEMPLATE = "Run data: {context}"

    def _context(self, worktree, entry, stage="coding"):
        item = {"key": f"{REPO}#{NUM}", "repo": REPO, "number": NUM,
                "action": f"spawn-{stage}"}
        with mock.patch.object(scan, "latest_owner_comment", lambda *a, **k: ""):
            prompt = scan.worker_prompt(self.TEMPLATE, {"gate_owner": "aethen22"},
                                        item, entry, stage, 1, worktree)
        return json.loads(prompt.split("Run data: ", 1)[1])

    def test_no_remote_spec_path_when_the_local_file_is_absent(self):
        tmp = tempfile.mkdtemp(prefix="fsf-spec45-")
        context = self._context(tmp, {"spec_comment": f"{REPO}#{NUM}#issuecomment-IC_1"})
        self.assertNotIn("spec", context)
        self.assertEqual(context["spec_comment"], f"{REPO}#{NUM}#issuecomment-IC_1")

    def test_local_spec_path_is_named_only_when_it_exists(self):
        tmp = tempfile.mkdtemp(prefix="fsf-spec45b-")
        os.makedirs(os.path.join(tmp, "docs", "specs"))
        with open(os.path.join(tmp, "docs", "specs", f"issue-{NUM}.md"), "w", encoding="utf-8") as fh:
            fh.write("spec\n")
        context = self._context(tmp, {})
        self.assertTrue(context["spec"].endswith(f"docs/specs/issue-{NUM}.md"))
        self.assertIn(f"{REPO}#{NUM}", context["spec_comment"])

    def test_spec_stage_switches_revision_proof_to_comments(self):
        entry = {}
        self._context("", entry, stage="spec")
        self.assertTrue(entry.get("spec_local"))


if __name__ == "__main__":
    unittest.main()
