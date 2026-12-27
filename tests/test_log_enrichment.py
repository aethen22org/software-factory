"""Tests for #45 S2: the job log carries thought/commands/tools/answers/actions/tool_calls,
redacted, without breaking the old schema or daily-review parsing.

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
    from test_sync_runtime import ROOT, dec, make_repo, sync_env
except ImportError:                                  # imported as tests.test_log_enrichment
    from tests.test_sync_runtime import ROOT, dec, make_repo, sync_env

LOG_SCRIPT = os.path.join(ROOT, "scripts", "factory-log.py")
REVIEW_SCRIPT = os.path.join(ROOT, "scripts", "daily-review.py")


def _load(name):
    path = os.path.join(ROOT, "scripts", name)
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


enrich = _load("log_enrich.py")
SHA = "0123456789abcdef0123456789abcdef01234567"
TOKEN = "ghp_" + "A" * 36

TRANSCRIPT = "\n".join([
    "Query: You are a detached Software Factory worker. Stage: CODING (attempt 1) "
    "for aethen22org/software-factory#45.",
    "────────────────────────────────────────",
    "Let me read the spec comment and the current labels before touching code.",
    "∴ Thought for 2s",
    "────────────────────────────────────────",
    f"💻 $ gh issue view 45 --repo aethen22org/software-factory --json labels  1.2s",
    "────────────────────────────────────────",
    'read_file("docs/specs/issue-45.md") to compare the approved scope.',
    "────────────────────────────────────────",
    f'✗ $ python -c "print(GH_TOKEN=\'{TOKEN}\')" [BLOCKED: denied]',
    "────────────────────────────────────────",
    f"Factory coding: N={SHA}",
    "Factory findings: F1 F2",
    "Factory verdict: F1 fixed",
    f"Factory head: {SHA}",
    "PR #46 opened and all suites pass. Ready for review.",
    "────────────────────────────────────────",
    "Resume this session with:",
    "  hermes --resume local-abc",
    "Session:        local-abc",
    "Duration:       9m 9s",
    "Messages:       23 (1 user, 21 tool calls)",
])

OLD_KEYS = {"ts", "kind", "item", "stage", "status", "duration_s", "worker", "error", "note"}


def log_line(env, args):
    p = subprocess.run([sys.executable, LOG_SCRIPT, *args], env=env, capture_output=True)
    assert p.returncode == 0, dec(p.stderr)
    with open(env["FACTORY_PROGRESS"], encoding="utf-8") as fh:
        return json.loads(fh.read().strip().splitlines()[-1])


class ExtractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-log45-")
        self.out = os.path.join(self.tmp, "aethen22org-software-factory-45-coding-1.out")
        with open(self.out, "w", encoding="utf-8") as fh:
            fh.write(TRANSCRIPT)

    def test_fields_from_a_synthetic_transcript(self):
        detail = enrich.extract_transcript(self.out)
        self.assertTrue(detail["finished"])
        self.assertEqual(detail["tool_calls"], 21)
        self.assertEqual(detail["duration_s"], 549.0)
        self.assertIn("terminal", detail["tools"])
        self.assertIn("read_file", detail["tools"])
        self.assertTrue(any("gh issue view" in c for c in detail["commands"]))
        self.assertIn("verdict:F1 fixed", detail["actions"])
        self.assertIn("findings:F1 F2", detail["actions"])
        self.assertIn("Ready for review", detail["answers"])
        self.assertNotIn("Resume this session", detail["answers"])
        self.assertIn("spec comment", detail["thought"])

    def test_credentials_never_survive(self):
        blob = json.dumps(enrich.extract_transcript(self.out))
        self.assertNotIn(TOKEN, blob)
        self.assertIn("<redacted>", blob)
        self.assertIn(SHA, blob)      # a git sha is the pipeline's own evidence

    def test_unreadable_transcript_is_empty_not_fatal(self):
        self.assertEqual(enrich.extract_transcript(""), {})
        self.assertEqual(enrich.extract_transcript(os.path.join(self.tmp, "missing.out")), {})
        broken = os.path.join(self.tmp, "broken.out")
        with open(broken, "wb") as fh:
            fh.write(b"\xff\xfe truncated")
        self.assertIsInstance(enrich.extract_transcript(broken), dict)

    def test_caps(self):
        fields = enrich.fields(thought="x" * 5000, commands=[f"cmd{i}" for i in range(60)],
                               tools=[f"tool{i}" for i in range(30)])
        self.assertLessEqual(len(fields["thought"]), enrich.THOUGHT_LIMIT)
        self.assertEqual(len(fields["commands"]), enrich.COMMANDS_MAX)
        self.assertEqual(len(fields["tools"]), enrich.TOOLS_MAX)


class LogEventTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-log45e-")
        self.repo = make_repo(self.tmp)
        self.env = sync_env(self.repo, self.tmp)

    def test_old_caller_emits_exactly_the_old_schema(self):
        event = log_line(self.env, ["--item", "Aethen22/x#1", "--stage", "triage",
                                    "--status", "ok", "--duration", "12", "--worker", "strata"])
        self.assertEqual(set(event), OLD_KEYS)

    def test_self_report_adds_the_new_fields(self):
        event = log_line(self.env, ["--item", "Aethen22/x#1", "--stage", "coding",
                                    "--status", "ok", "--duration", "30", "--worker", "strata",
                                    "--thought", "read the spec, patched two scripts",
                                    "--commands", "git status --short",
                                    "--commands", "gh pr create",
                                    "--tools", "terminal,patch",
                                    "--answer", "PR opened, suites green",
                                    "--actions", f"commit:{SHA[:8]}", "--actions", "pr:46",
                                    "--tool-calls", "9"])
        self.assertEqual(event["thought"], "read the spec, patched two scripts")
        self.assertEqual(event["commands"], ["git status --short", "gh pr create"])
        self.assertEqual(event["tools"], ["patch", "terminal"])
        self.assertEqual(event["actions"], [f"commit:{SHA[:8]}", "pr:46"])
        self.assertEqual(event["tool_calls"], 9)

    def test_transcript_mode_fills_detail_without_a_second_line(self):
        transcript = os.path.join(self.tmp, "x-coding-1.out")
        with open(transcript, "w", encoding="utf-8") as fh:
            fh.write(TRANSCRIPT)
        before = len(open(self.env["FACTORY_PROGRESS"], encoding="utf-8").read().splitlines()) \
            if os.path.isfile(self.env["FACTORY_PROGRESS"]) else 0
        event = log_line(self.env, ["--item", "aethen22org/software-factory#45",
                                    "--stage", "coding", "--status", "ok", "--worker", "strata",
                                    "--transcript", transcript])
        after = len(open(self.env["FACTORY_PROGRESS"], encoding="utf-8").read().splitlines())
        self.assertEqual(after - before, 1)
        self.assertEqual(event["duration_s"], 549.0)      # measured from the footer
        self.assertEqual(event["tool_calls"], 21)
        self.assertNotIn(TOKEN, json.dumps(event))


class DailyReviewCompatibilityTest(unittest.TestCase):
    def test_enriched_lines_parse_and_report_the_same_health_in_both_encodings(self):
        tmp = tempfile.mkdtemp(prefix="fsf-log45d-")
        repo = make_repo(tmp)
        env = sync_env(repo, tmp)
        progress = env["FACTORY_PROGRESS"]
        now = datetime.now(timezone.utc).isoformat()
        plain = {"ts": now, "kind": "stage", "item": "Aethen22/x#1", "stage": "coding",
                 "status": "ok", "duration_s": 40.0, "worker": "strata", "error": "", "note": ""}
        rich = dict(plain, thought="patched scripts", commands=["git diff"], tools=["terminal"],
                    answers="done", actions=["pr:46"], tool_calls=7)
        for event in (plain, rich):
            with open(progress, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, sort_keys=True) + "\n")
        for utf8 in (True, False):
            run_env = dict(env)
            if utf8:
                run_env["PYTHONUTF8"] = "1"
            else:
                run_env.pop("PYTHONUTF8", None)
            p = subprocess.run([sys.executable, REVIEW_SCRIPT, "--hours", "24",
                                "--cleanup", "off"], env=run_env, capture_output=True)
            self.assertEqual(p.returncode, 0, dec(p.stderr))
            out = dec(p.stdout)
            self.assertIn("stage coding n=2 fail=0 escalated=0 avg_s=40", out)
            self.assertIn("stalled none", out)


if __name__ == "__main__":
    unittest.main()
