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
from pathlib import Path
from unittest import mock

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


def run_log(env, args):
    p = subprocess.run([sys.executable, LOG_SCRIPT, *args], env=env, capture_output=True)
    assert p.returncode == 0, dec(p.stderr)
    return dec(p.stdout)


def log_line(env, args):
    run_log(env, args)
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
        self.assertNotIn("actions", detail)  # prose is not proof of a report write
        self.assertIn("Ready for review", detail["answers"])
        self.assertNotIn("Resume this session", detail["answers"])
        self.assertIn("spec comment", detail["thought"])

    def test_colored_hermes_output_omits_private_blocks_and_wait_banner(self):
        separator = "\x1b[2m" + "─" * 40 + "\x1b[0m\n"
        raw = separator.join([
            "Query: never log this\n",
            "private text\n$ echo private\n\x1b[2m∴ Thought for 2s\x1b[0m\n",
            "\n📖 \x1b[32mRead\x1b[0m spec.md  0.1s\n🔧 Patch file  0.2s\n",
            "💻 \x1b[32m$\x1b[0m gh pr view 49  \x1b[2m1.0s\x1b[0m\n",
            "\n", "\x1b[1;38;5;4m☤ Hermes\x1b[0m\nFinished the review.\n",
            "⏳ Waiting for background process completion before ending this one-shot run\n"])
        Path(self.out).write_text(raw + TRANSCRIPT[TRANSCRIPT.index("Resume this session"):], encoding="utf-8")
        data = enrich.extract_transcript(self.out)
        self.assertEqual(data["tools"], ["patch", "read_file", "terminal"])
        self.assertEqual(data["commands"], ["gh pr view 49"])
        self.assertEqual(data["answers"], "Finished the review.")
        self.assertNotIn("private", str(data))
        self.assertNotIn("never log", str(data))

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
        self.assertEqual(enrich.extract_transcript(broken), {})

    def test_only_complete_trailing_summary_and_public_output(self):
        for text in (TRANSCRIPT.split("Duration:")[0], TRANSCRIPT + "\nstill running",
                     TRANSCRIPT.replace("9m 9s", "9m unfinished"),
                     "Query: user\n$ git diff\nSession: echoed\nunfinished"):
            Path(self.out).write_text(text, encoding="utf-8")
            self.assertEqual(enrich.extract_transcript(self.out), {})
        text = TRANSCRIPT.replace("Let me read", "<think>private trace</think>Let me read")
        Path(self.out).write_text(text, encoding="utf-8")
        detail = enrich.extract_transcript(self.out)
        self.assertNotIn("private trace", str(detail))
        self.assertNotIn("Query:", str(detail))
        self.assertNotIn("read_file", detail["answers"])

    def test_strip_credentials_before_parsing_actions(self):
        text = TRANSCRIPT.replace("Ready for review.", "Authorization: Bearer gate:example\n"
                                  "var_name=commit:abababa\nexport foo=tests:7/11")
        Path(self.out).write_text(text, encoding="utf-8")
        detail = json.dumps(enrich.extract_transcript(self.out))
        for sample in ("gate:example", "abababa", "tests:7/11"):
            self.assertNotIn(sample, detail)

    def test_failed_log_append_does_not_consume_attempt(self):
        scan = _load("factory-scan.py")
        entry = {"stage": "coding", "coding_attempt": 1, "run_out": self.out}
        with mock.patch.object(scan.factory_config, "append_progress", side_effect=OSError):
            self.assertIs(scan.collect_summary("test/repo#1", entry), False)
        self.assertNotIn("collected_out", entry)
        with mock.patch.object(scan.factory_config, "append_progress") as append:
            scan.collect_summary("test/repo#1", entry)
            append.assert_called_once()
        self.assertEqual(entry["collected_out"], self.out)

    def test_lock_released_scan_collects_once_without_a_worktree(self):
        scan = _load("factory-scan.py")
        progress = Path(self.tmp, "progress.jsonl")
        key = "aethen22org/software-factory#45"
        entry = {"stage": "coding", "coding_attempt": 1, "lock": None, "run_out": self.out,
                 "run_actions": ["gate:approve-spec", "label-add:factory:working-coding"]}
        # F15: each action is supported by a separate result, not command text.
        sep = "────────────────────────────────────────"
        tool_lines = (f"💻 $ git commit -m fix  1.1s\n[main {SHA}] fix\n{sep}\n"
                      f"💻 $ git push origin main:topic\n   abc1234..{SHA} main -> topic\n{sep}\n"
                      f"💻 $ python -m unittest\nRan 13 tests in 0.1s\n\nOK\n{sep}\n")
        Path(self.out).write_text(TRANSCRIPT.replace("Factory findings:",
                                                     tool_lines + "Factory findings:"), encoding="utf-8")
        with mock.patch.multiple(scan, resolve_locations=lambda: ({}, {}), STATE=self.tmp,
                                 PROGRESS=str(progress), LEDGER=str(Path(self.tmp, "ledger.json")),
                                 repo_list=lambda cfg: ([], [])):
            scan.save_ledger({key: entry})
            scan.main()
            scan.main()
            self.assertEqual(scan.load_ledger()[key]["collected_out"], self.out)
        rows = [json.loads(line) for line in progress.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r["kind"] for r in rows], ["worker-summary", "tick", "tick"])
        self.assertEqual(rows[0]["duration_s"], 549)
        self.assertEqual(rows[0]["attempt"], 1)
        for action in (*entry["run_actions"], f"commit:{SHA}", f"push:topic@{SHA}", "tests:13/13"):
            self.assertIn(action, rows[0]["actions"])

    def test_prose_examples_never_become_actions(self):
        """F15: narrative text, even a sentence explicitly shaped like a label command, is
        not evidence that anything executed."""
        text = TRANSCRIPT.replace(
            "PR #46 opened and all suites pass. Ready for review.",
            "Example only: gh issue edit 45 --add-label factory:draft would queue the item, "
            f"and commit:{SHA[:10]} push:topic@{SHA[:10]} would publish it. Nothing ran.")
        Path(self.out).write_text(text, encoding="utf-8")
        detail = enrich.extract_transcript(self.out)
        for wrong in ("label-add:factory:draft", f"commit:{SHA[:10]}", f"push:topic@{SHA[:10]}"):
            self.assertNotIn(wrong, detail.get("actions", []))

    def test_only_this_attempts_published_report_supplies_review_actions(self):
        scan = _load("factory-scan.py")
        entry = {"stage": "adversary", "adversary_attempt": 3, "pr": 46, "run_out": self.out,
                 "run_started_at": "2026-01-02T00:00:00Z"}
        body = (f"Factory adversary: N={SHA}\nAttempt 3: PR #46\nFactory findings:\n"
                f"Factory head: {SHA}\nFactory verdict: F7 fixed\n<!-- factory-bot -->")
        row = {"state": "COMMENTED", "user": {"login": "Owner"}, "commit_id": SHA,
               "submitted_at": "2026-01-03T00:00:00Z", "body": body}
        other = dict(row, body=body.replace("F7", "F9"))
        rows = [dict(other, submitted_at="2026-01-01T00:00:00Z"), dict(other, commit_id="c" * 40),
                dict(other, user={"login": "foreign"}), dict(other, body=other["body"].replace("Attempt 3", "Attempt 2")), row]
        with mock.patch.object(scan, "_api_rows", return_value=rows), \
             mock.patch.object(scan.factory_config, "append_progress") as append:
            scan._finding_ids({"gate_owner": "owner"}, "test/repo", 46, [], entry, snapshot={"headRefOid": SHA})
            scan.collect_summary("test/repo#1", entry)
        event = json.loads(append.call_args.args[1])
        self.assertEqual(event["actions"], ["pr:46", "verdict:F7 fixed"])
        entry.update(stage="review", review_attempt=3)
        entry.pop("collected_out")
        entry.pop("run_actions")
        review = {"author": row["user"], "state": "COMMENTED", "commit": {"oid": SHA},
                  "submittedAt": row["submitted_at"], "body": f"Factory review: N={SHA}\nAttempt 3: PR #46\n"
                  "Factory findings: F8 path:1\n<!-- factory-bot -->"}
        for _ in range(2):  # a second snapshot before the footer is collected
            scan._record_review_actions({"gate_owner": "owner"}, entry,
                                        {"headRefOid": SHA, "number": 46, "reviews": [review]})
        self.assertEqual(entry["run_actions"], ["pr:46", "findings:F8"])

    def test_real_push_keeps_a_factory_length_branch_unredacted(self):
        """F15: push:<branch> names verified Git identity, so a long factory branch must not
        be redacted by the generic long-token rule."""
        branch = "factory-software-factory-45"
        text = TRANSCRIPT.replace("PR #46 opened and all suites pass. Ready for review.",
                                  "────────────────────────────────────────\n"
                                  f"💻 $ git push origin {branch}  1.4s\n"
                                  f"  abc1234..3456789  HEAD -> {branch}\n")
        Path(self.out).write_text(text, encoding="utf-8")
        detail = enrich.extract_transcript(self.out)
        self.assertIn(f"push:{branch}@3456789", detail["actions"])

    def test_commands_are_attempts_not_confirmed_results(self):
        block = ("$ echo gh issue edit 45 --add-label draft\ngh issue edit 45 --add-label draft\n"
                 "$ echo git push\nabc1234..bbbbbbb  main -> fake\n"
                 "$ git push origin topic\n ! [rejected] topic -> topic\n"
                 "$ git commit -m 'commit:abcdef0'\nnothing to commit\n"
                 "$ python -m pytest\n13/13 tests passed\n")
        Path(self.out).write_text(TRANSCRIPT.replace("Factory coding:", block + "Factory coding:"),
                                  encoding="utf-8")
        data = enrich.extract_transcript(self.out)
        self.assertIn("git push origin topic", data["commands"])
        self.assertIn("tests:13/13", data["actions"])
        self.assertFalse(any(a.startswith(("label-", "push:", "commit:")) for a in data["actions"]))

    def test_preview_push_unittest_rules_and_old_review_output(self):
        # A Git preview prints the same update as a push. unittest's ASCII rule
        # is tool output, not the box-drawing delimiter between tools.
        block = ("$ git push --dry-run origin HEAD:topic\n   abc1234..3456789  HEAD -> topic\n"
                 "$ git push -n origin HEAD:topic\n   abc1234..3456789  HEAD -> topic\n"
                 "$ python -m unittest\n.....\n" + "-" * 70 + "\nRan 5 tests in 0.015s\n\nOK\n"
                 "$ gh api repos/test/x/pulls/7/reviews\nFactory findings: F7 p:1\n"
                 "Factory verdict: F7 fixed\nFactory head: " + SHA + "\nAttempt 2: PR #7\n")
        Path(self.out).write_text(block + "─" * 40 + "\nFinished.\nResume this session with:" +
                                  TRANSCRIPT.split("Resume this session with:")[1], encoding="utf-8")
        detail = enrich.extract_transcript(self.out)
        self.assertIn("git push -n origin HEAD:topic", detail["commands"])
        self.assertEqual(detail.get("actions"), ["tests:5/5"])

    def test_quoted_and_block_assignments_are_redacted_whole(self):
        """F13: a quoted or block-scalar assignment is ONE value across newlines, so the
        second line of a secret can never survive."""
        secret = "ghp_" + "S" * 30
        for shape in (f'export GH_TOKEN="{secret}\n{secret}-tail"',
                      f"GH_TOKEN: |\n  {secret}\n  {secret}-tail",
                      f"GH_TOKEN={secret}\\\n{secret}-tail"):
            with self.subTest(shape=shape[:24]):
                text = TRANSCRIPT.replace("PR #46 opened and all suites pass. Ready for review.",
                                          "────────────────────────────────────────\n"
                                          f"💻 $ cat env  {shape}\n")
                Path(self.out).write_text(text, encoding="utf-8")
                blob = json.dumps(enrich.extract_transcript(self.out))
                self.assertNotIn(secret, blob)
                self.assertNotIn(secret + "-tail", blob)

    def test_caps(self):
        fields = enrich.fields(thought="x" * 5000, commands=[f"cmd{i}" for i in range(60)],
                               tools=[f"tool{i}" for i in range(30)])
        self.assertLessEqual(len(fields["thought"]), enrich.THOUGHT_LIMIT)
        self.assertEqual(len(fields["commands"]), enrich.COMMANDS_MAX)
        self.assertEqual(len(fields["tools"]), enrich.TOOLS_MAX)

    def test_footer_rejects_quoted_isolated_and_incomplete_markers(self):
        scan = _load("factory-scan.py")
        complete = TRANSCRIPT[TRANSCRIPT.index("Resume this session with:"):]
        for tail in ("Resume this session", "Session: x", "Resume this session\nSession: x",
                     "> " + complete, "~~~python\n" + complete, complete + "\n~~~",
                     complete.replace("Session:", "Session: other"),
                     complete + "\nmore work", "\n".join(reversed(complete.splitlines()))):
            Path(self.out).write_text(tail, encoding="utf-8")
            self.assertFalse(scan.run_finished({"run_out": self.out}), tail)
            self.assertEqual(enrich.extract_transcript(self.out), {})


class LogEventTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-log45e-")
        self.repo = make_repo(self.tmp)
        self.env = sync_env(self.repo, self.tmp)

    def test_reject_invalid_elapsed_seconds_without_appending(self):
        before = Path(self.env["FACTORY_PROGRESS"]).read_bytes() if Path(self.env["FACTORY_PROGRESS"]).exists() else b""
        for duration in ("-1", "nan", "inf", "86401", "1798343913"):
            result = subprocess.run([sys.executable, LOG_SCRIPT, "--duration", duration],
                                    env=self.env, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"elapsed seconds", result.stderr)
        path = Path(self.env["FACTORY_PROGRESS"])
        self.assertEqual(path.read_bytes() if path.exists() else b"", before)
        self.assertEqual(log_line(self.env, ["--duration", "86400"])["duration_s"], 86400)

    def test_old_caller_emits_exactly_the_old_schema(self):
        event = log_line(self.env, ["--item", "Aethen22/x#1", "--stage", "triage",
                                    "--status", "ok", "--duration", "12", "--worker", "strata"])
        self.assertEqual(set(event), OLD_KEYS)

    def test_missing_duration_warns_once_and_preserves_the_stage_event(self):
        out = run_log(self.env, ["--stage", "coding", "--status", "ok"])
        lines = Path(self.env["FACTORY_PROGRESS"]).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        event = json.loads(lines[0])
        self.assertEqual(set(event), OLD_KEYS)
        self.assertEqual(event["duration_s"], 0.0)
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn('logged {"kind": "stage", "item": "", "stage": "coding", "status": "ok"}', out)
        self.assertEqual(out.count("duration-zero"), 1)
        self.assertIn("scanner", out)
        self.assertIn("run transcript", out)

    def test_zero_warning_only_for_terminal_stages_without_a_measurement(self):
        for status in ("ok", "fail", "blocked", "escalated"):
            with self.subTest(status=status):
                out = run_log(self.env, ["--stage", "coding", "--status", status, "--duration", "0",
                                         "--error", "private detail", "--transcript", os.path.join(self.tmp, "missing.out")])
                self.assertEqual(out.count("duration-zero"), 1)
                self.assertNotIn("private detail", out)
                self.assertNotIn("missing.out", out)
        for args in (["--status", "skipped"], ["--kind", "proposal"], ["--duration", "1"]):
            with self.subTest(args=args):
                out = run_log(self.env, ["--stage", "coding", *args])
                self.assertNotIn("duration-zero", out)
                self.assertEqual(len(out.splitlines()), 1)

    def test_serialized_cli_and_transcript_strip_entire_credentials(self):
        sample = ("Authorization: Bearer harmless-sample\n-----BEGIN PRIVATE KEY-----\n"
                  "SYNTHETIC PAYLOAD\n-----END PRIVATE KEY-----\nFOO='short value'\n"
                  "OPENAI_API_KEY=sample-value\nabcdefghijklmnopqrstuvwxyz\n123456789012345678901234")
        transcript = Path(self.tmp, "report.out")
        transcript.write_text(TRANSCRIPT.replace("Ready for review.", sample), encoding="utf-8")
        for args in (["--answer", sample, "--actions", sample, "--commands", sample, "--thought", sample],
                     ["--transcript", str(transcript)]):
            event = json.dumps(log_line(self.env, args))
            self.assertIn("<redacted>", event)
            for value in ("harmless-sample", "SYNTHETIC", "short value", "sample-value", "abcdefghi", "123456789012345678901"):
                self.assertNotIn(value, event)

    def test_short_multiline_tails_never_reach_serialized_events(self):
        transcript = Path(self.tmp, "multiline.out")
        sample = ("GH_TOKEN=abc\\\nmid\\\ntail-one\n"
                  'GH_TOKEN =  "start\\"quoted\ntail-two"\n'
                  "export GH_TOKEN= 'start\ntail-three'\n"
                  'GH_TOKEN = "incomplete\ntail-four')
        transcript.write_text(TRANSCRIPT.replace("Ready for review.", "\n" + sample), encoding="utf-8")
        for args in (["--answer", sample, "--actions", sample, "--commands", sample],
                     ["--transcript", str(transcript)]):
            blob = json.dumps(log_line(self.env, args))
            self.assertIn("<redacted>", blob)
            self.assertNotIn("tail-", blob)

    def test_multiline_authorization_is_removed_before_parsing_both_inputs(self):
        sample = ('Authorization: sample\r\n  Basic tail-folded\r\n\tmore-tail\n'
                  'Authorization: "sample\ntail-quoted"\n'
                  "Authorization: 'sample\ntail-single'\n"
                  'authorization: sample\\\ntail-slash\\\ntail-last\n'
                  'Authorization:\n  Basic tail-empty\n'
                  'Authorization: "sample\ntail-open')
        transcript = Path(self.tmp, "headers.out")
        transcript.write_text(TRANSCRIPT.replace("Ready for review.", "\n" + sample), encoding="utf-8")
        for args in (["--answer", sample, "--actions", sample, "--commands", sample],
                     ["--transcript", str(transcript)]):
            blob = json.dumps(log_line(self.env, args))
            self.assertIn("<redacted>", blob)
            self.assertNotIn("tail", blob)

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

    def test_comma_separated_cli_values_split_one_entry_per_item(self):
        """F26: argparse append means every flag value arrives as its own list element, so
        comma-separated input must still split, with ``\\,`` for a literal comma."""
        base = ["--item", "Aethen22/x#1", "--stage", "coding", "--status", "ok",
                "--duration", "30", "--worker", "strata"]
        event = log_line(self.env, base + ["--commands", "git status,git diff",
                                           "--actions", "pr:49,tests:3/3"])
        self.assertEqual(event["commands"], ["git status", "git diff"])
        self.assertEqual(event["actions"], ["pr:49", "tests:3/3"])
        mixed = log_line(self.env, base + ["--commands", "git status , git diff",
                                           "--commands", "gh pr create"])
        self.assertEqual(mixed["commands"], ["git status", "git diff", "gh pr create"])
        literal = log_line(self.env, base + ["--actions", r"label-add:bug\,fix"])
        self.assertEqual(literal["actions"], ["label-add:bug,fix"])
        # Deduplication and caps apply per entry, not to the joined blob.
        repeated = log_line(self.env, base + ["--commands", "git status,git status",
                                              "--commands", "git status"])
        self.assertEqual(repeated["commands"], ["git status"])
        many = log_line(self.env, base + ["--commands", ",".join(f"cmd{i}" for i in range(60))])
        self.assertEqual(len(many["commands"]), enrich.COMMANDS_MAX)
        self.assertTrue(all(len(c) <= enrich.COMMAND_LIMIT for c in many["commands"]))

    def test_transcript_mode_fills_detail_without_a_second_line(self):
        transcript = os.path.join(self.tmp, "x-coding-1.out")
        with open(transcript, "w", encoding="utf-8") as fh:
            fh.write(TRANSCRIPT)
        progress = Path(self.env["FACTORY_PROGRESS"])
        before = len(progress.read_text(encoding="utf-8").splitlines()) if progress.exists() else 0
        out = run_log(self.env, ["--item", "aethen22org/software-factory#45",
                                 "--stage", "coding", "--status", "ok", "--worker", "strata",
                                 "--transcript", transcript])
        self.assertNotIn("duration-zero", out)
        lines = progress.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines) - before, 1)
        event = json.loads(lines[-1])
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
