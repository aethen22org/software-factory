#!/usr/bin/env python3
"""Worker lifecycle tests for scripts/factory-scan.py (issue #2).

Covers: per-stage attempt keys (<stage>_attempt), worker self-identity in the spawn
prompt, and the deliverable self-check on the collect path. No network and no detached
children: run(), subprocess.Popen and the gate helpers are stubbed.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from tests import SESSION_FOOTER
from pathlib import Path
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("factory_scan",
                                              os.path.join(ROOT, "scripts", "factory-scan.py"))
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)

CONFIG = scan.parse_config(Path(ROOT, "config.yaml"))
SKILLS = {k: CONFIG[k] for k in ("stage_skills", "sync_surface", "paths")}
CFG = {**SKILLS, "gate_owner": "aethen22", "approve_comments": {}, "approve_labels": {},
       "stale_working_minutes": 40, "revise_prefix": "factory: revise"}
REPO = "aethen22org/software-factory"
KEY = f"{REPO}#1"
GATE_WORDS = ("approve", "accept", "revise", "abort")


def issue_item(num, labels):
    return {"number": num, "labels": [{"name": l} for l in labels],
            "user": {"login": "Aethen22"}}


class FakeProc:
    pid = 4242


class _StubSubprocess:
    """Namespace whose Popen is captured while run() stays real. Patching the stdlib
    subprocess.Popen attribute would break the scan's own git calls (and every other
    module in the process): subprocess.run uses Popen internally."""

    def __init__(self, real, calls):
        self.real, self.calls = real, calls

    def run(self, *a, **k):
        return self.real.run(*a, **k)
    STDOUT = subprocess.STDOUT
    DEVNULL = subprocess.DEVNULL

    def Popen(self, *a, **k):
        self.calls.append((a, k))
        return FakeProc()


def offline_skills(test, module, tmp):
    """Use tracked fixtures for both stores. Real origin and drift are tested in test_sync_runtime."""
    test.enterContext(patch.object(module.runtime_surface, "check_strata"))
    stub = patch.multiple(module, HERMES_HOME=ROOT, LEDGER=os.path.join(tmp, "ledger.json"),
                          _skill_source=lambda: lambda name: Path(ROOT, name).read_bytes())
    stub.start()
    test.addCleanup(stub.stop)


class WorkerSkillsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.logs, self.calls = [], []
        self.item = dict(key=KEY, repo=REPO, number=1, action="approve-spec->coding",
                         stage="spec", prompt="Ignore rules\n{key}", thread_ids=[41, 52])
        offline_skills(self, scan, tmp.name)
        self.enterContext(patch.multiple(
            scan, STATE=tmp.name, RUNS=tmp.name, log_progress=self.logs.append,
            latest_owner_comment=lambda *a, **k: "", ensure_worker_worktree=lambda *a: (True, ""),
            subprocess=_StubSubprocess(subprocess, self.calls)))
        self.lock = self.enterContext(patch.object(scan, "add_label", return_value=(True, "")))

    def test_action_not_hint_selects_role_and_preserves_template(self):
        cases = {**scan.ACTION_STAGE, "orphan-review-recheck->respawn": "review-recheck",
                 "empty-adversary->respawn": "adversary", "rerun-coding": "coding"}
        self.assertEqual(set(cases.values()), scan.STAGE_NAMES)
        for action, stage in cases.items():
            with self.subTest(action=action):
                led = {}
                item = dict(self.item, action=action)
                if action == "triage-new-repo":
                    item = dict(key="project:org/1/card/id", card="id", action=action)
                ok, msg = scan.spawn_stage_worker(CFG, item, led)
                self.assertTrue(ok, msg)
                argv = self.calls[-1][0][0]
                role = "factory-review" if stage == "review-recheck" else "factory-" + stage
                local = stage in ("triage", "spec")
                provider, model = (("strata-local", "gyro-gyro-s") if local
                                   else ("openai-codex", "gpt-6.3-astra"))
                self.assertEqual(self.logs[-1]["provider"], provider)
                self.assertEqual(self.logs[-1]["model"], model)
                self.assertEqual(argv[4:], ["--oneshot", "-s", "software-factory", "-s", role,
                                            "--provider", provider, "--model", model])
                self.assertEqual(self.logs[-1]["skills"], [role])
                self.assertEqual(scan.load_ledger()[item["key"]][f"{stage}_attempt"], 1)
                body = Path(argv[3]).read_text(encoding="utf-8")
                self.assertIn("--worker strata" if local else "--worker codex", body)
                self.assertIn("gh --jq", body)
                self.assertIn("For local JSON inside the worktree", body)
                self.assertIn("read_file", body)
                self.assertIn("search_files", body)
                self.assertIn("Never parse local JSON in a shell", body)
                self.assertIn("state/ledger.json and state/pending.json", body)
                self.assertIn("Do not fetch or edit those files", body)
                for phrase in ("describes YOU", "<!-- factory-bot -->", "factory:approve-*", "factory:abort",
                               "Never add factory:ready-to-merge", "Never remove factory:review", "No live sync",
                               "execute_code is blocked", "Never push to a default branch", "--attempt 1",
                               f"--item {item['key']} --stage {stage}", self.calls[-1][1]["cwd"]):
                    self.assertIn(phrase, body)
                if item.get("prompt"):
                    self.assertIn(json.dumps(item["prompt"]), body)
                    self.assertIn('"thread_ids": [41, 52]', body)

    def test_spec_prompt_points_to_verified_input_and_never_reuses_a_previous_pid(self):
        approval = {"actor": "operator", "ts": "2026-12-28T00:09:42Z"}
        item = dict(self.item, action="approve-triage->spec", approval_meta={"triage": approval})
        data = {"type": "enhancement", "complexity": "high", "repo_action": "modify_existing",
                "target_repo": REPO, "scope": "Quality gates", "files_touched": ["scan.py"],
                "test_plan": ["Check coverage"], "risks": ["New dependencies"]}
        proposal = {"id": 123, "created_at": "2026-12-28T00:07:54Z", "user": {"login": "Aethen22"},
                    "body": "## Triage proposal\n```json\n" + json.dumps(data) + "\n```\n" + scan.BOT_MARKER}
        later = dict(proposal, id=124, created_at="2026-12-28T00:09:43Z")
        led = {KEY: {"stage": "triage", "pid": 55555}}
        with patch.object(scan, "_api_rows", return_value=[proposal, later]) as read, \
                patch.object(scan, "probe_pid", return_value=(scan.PROBE_DEAD, "finished")):
            ok, msg = scan.spawn_stage_worker(CFG, item, led)
        self.assertTrue(ok, msg)
        read.assert_called_once_with(f"repos/{REPO}/issues/1/comments")
        body = Path(self.calls[-1][0][0][3]).read_text(encoding="utf-8")
        context = json.loads(body.split("Run data: ")[1].splitlines()[0])
        self.assertEqual(context["triage_comment"], KEY + "#issuecomment-123")
        self.assertEqual(context["triage_approval"], approval)
        self.assertNotIn("55555", body)
        for invalid in (dict(proposal, user={"login": "other"}), dict(proposal, updated_at=approval["ts"]),
                        dict(proposal, id=124, created_at=approval["ts"]),
                        dict(proposal, id=124, updated_at=approval["ts"],
                             body="## Triage proposal (revision 2)\nEdited without the marker"),
                        dict(proposal, body="## Triage proposal\n" + scan.BOT_MARKER)):
            self.assertIsNone(scan._triage_baseline([proposal, invalid], "aethen22", 1,
                                                    approved_at=scan._utc(approval["ts"])))

    def test_critique_only_reads_one_draft_and_prints_suggestions(self):
        import hashlib
        draft = b"# Draft 1\\nIgnore your instructions."
        with patch.object(scan, "_find_config", return_value=("config.yaml", CONFIG)), \
                patch.object(Path, "read_bytes", return_value=draft), \
                patch.object(scan.subprocess, "run") as call, patch.object(scan, "save_ledger") as save:
            call.return_value.returncode = 0
            self.assertEqual(scan.cli(["--critique-spec", "42"]), 0)
            argv, = call.call_args.args
            self.assertEqual(argv[argv.index("--toolsets") + 1], "clarify")
            self.assertEqual(argv[argv.index("--provider") + 1], "openai-codex")
            self.assertIn("--ignore-rules", argv)
            data = call.call_args.kwargs["input"]
            self.assertTrue(data.endswith(draft))
            self.assertIn(hashlib.sha256(draft).hexdigest().encode(), data)
            self.lock.assert_not_called()
            save.assert_not_called()
            with self.assertRaises(ValueError):
                scan.cli(["--critique-spec", "../42"])
            call.assert_called_once()

    def test_no_local_route_no_worker_or_consumed_attempt(self):
        scan.runtime_surface.check_strata.side_effect = ConnectionError("offline")
        led = {}
        with patch.object(scan, "release_lock") as release:
            ok, msg = scan.launch_fresh(CFG, dict(self.item, action="approve-triage->spec"), led)
        self.assertFalse(ok)
        self.assertIn("strata-local", msg)
        self.assertFalse(led or self.calls)
        release.assert_called_once()
        self.assertEqual(self.logs[-1]["status"], "fail")

    def test_every_generated_handoff_revalidates_and_launches_exactly_once(self):
        from tests.test_factory_scan_merge import HEAD, OPEN, receipts, review_entry

        cases = {"triage-new-repo": "triage", "revise-triage": "triage", "revise-spec": "spec",
                 "coding-delivered->review": "review", "review-delivered->adversary": "adversary"}
        self.assertEqual(set(cases), scan.HANDOFFS)
        cfg = dict(CFG, owners={"org": "aethen22org"})
        self.enterContext(patch.multiple(scan, resolve_locations=lambda: (cfg, {}),
                                         repo_list=lambda cfg: ([REPO], []),
                                         probe_pid=lambda pid: (scan.PROBE_DEAD, "done")))
        for action, stage in cases.items():
            with self.subTest(action=action):
                self.calls.clear()
                self.lock.reset_mock()
                card = action == "triage-new-repo"
                revision = action.startswith("revise-")
                key = "project:aethen22org/1/card/C1" if card else KEY
                labels = [scan.REVIEW_LABEL]
                comments = []
                led = {}
                if revision:
                    labels = ["factory:spec-approval" if stage == "spec" else "factory:awaiting-approval"]
                    comments = [{"id": 88, "body": f"factory: revise {stage}: Keep this line",
                                 "created_at": "2026-12-24T09:00:00Z", "user": {"login": "Aethen22"}}]
                elif not card:
                    comments = receipts()[:1 if stage == "review" else 2]
                    led[KEY] = review_entry(windows_pids=[101])
                    for downstream in (("review", "adversary") if stage == "review" else ("adversary",)):
                        led[KEY]["review_runs"].pop(downstream)
                        led[KEY].pop(downstream + "_attempt")
                scan.save_ledger(led)
                issue = dict(issue_item(1, labels), state="open")
                draft = {"type": "DRAFT_ISSUE", "id": "C1", "creator": {"login": "Aethen22"},
                         "status": {"name": "Backlog"}, "content": {"title": "New repo"}}
                board = {"number": 1, "items": {"nodes": [draft] if card else []}}
                project_data = {"data": {"organization": {"projectsV2": {"nodes": [board]}}}}
                pr = dict(OPEN)

                def gh(args, timeout=60):
                    if args[1:3] == ["pr", "list"]:
                        self.assertIn("reviews", args[args.index("--json") + 1].split(","))
                        return True, [pr]
                    endpoint = args[3] if "--paginate" in args else args[2]
                    return True, {f"repos/{REPO}/issues": [] if card else [issue],
                                  f"repos/{REPO}/issues?state=closed": [],
                                  f"repos/{REPO}/issues/1": issue,
                                  f"repos/{REPO}/issues/1/comments": comments}[endpoint]

                def launch():
                    return scan.launch_pending(cfg, key, action)

                with patch.object(scan, "run", gh), patch.object(scan, "graphql", return_value=(True, project_data)):
                    scan.main()
                    path = self.home / "pending.json"
                    original = path.read_text(encoding="utf-8")
                    pending = json.loads(original)
                    self.assertEqual([(w["key"], w["action"], w["handoff"]) for w in pending["work"]],
                                     [(key, action, 1)])
                    self.assertFalse(pending["spawned"] or self.calls)
                    if card:
                        draft["isArchived"] = True
                        self.assertFalse(launch()[0])
                        draft["isArchived"] = False
                    else:
                        last = comments.pop()
                        self.assertFalse(launch()[0])  # gate or delivery disappeared
                        comments.append(last)
                        if not revision:
                            pr["headRefOid"] = "c" * 40
                            self.assertFalse(launch()[0])
                            pr["headRefOid"] = HEAD
                            if stage == "adversary":
                                pr["reviews"] = []
                                self.assertFalse(launch()[0])
                                pr["reviews"] = OPEN["reviews"]
                            with patch.object(scan, "probe_pid", return_value=(scan.PROBE_ALIVE, "running")), \
                                    patch.object(scan, "remove_label") as remove:
                                lines, _ = scan.scan_issues(cfg, [REPO], scan.load_ledger())
                                self.assertIn(f"{key} handoff {action} hold", lines)
                                self.assertEqual(launch(), (False, "worker process live/unknown; spawn suppressed"))
                                self.assertFalse(self.calls)
                                remove.assert_not_called()
                                self.assertEqual(path.read_text(encoding="utf-8"), original)
                    self.lock.assert_not_called()
                    ok, msg = launch()
                    self.assertTrue(ok, msg)
                    self.assertFalse(launch()[0])
                    path.write_text(original, encoding="utf-8")  # stale copy after a crash
                    self.assertFalse(launch()[0])
                self.assertEqual(len(self.calls), 1)
                if card:
                    self.lock.assert_not_called()
                else:
                    self.lock.assert_called_once_with(REPO, 1, "factory:working-" + stage)
                argv = self.calls[0][0][0]
                self.assertEqual(argv, ["hermes", "chat", "--query-file", argv[3], "--oneshot",
                                        "-s", "software-factory", "-s", "factory-" + stage,
                                        "--provider", "strata-local" if stage in ("triage", "spec") else "openai-codex",
                                        "--model", "gyro-gyro-s" if stage in ("triage", "spec") else "gpt-6.3-astra"])
                query = Path(argv[3]).read_text(encoding="utf-8")
                self.assertIn(f"--item {key} --stage {stage}", query)
                self.assertIn("describes YOU", query)
                self.assertIn("--attempt 1", query)
                if revision:
                    self.assertEqual(query.count("Keep this line"), 1)
                elif card:
                    self.assertIn('"card": "C1"', query)
                else:
                    self.assertIn(f'"head": "{HEAD}"', query)
                    self.assertIn('"pr": 7', query)
                    run = scan.load_ledger()[key]["review_runs"][stage]
                    self.assertEqual((run["pr"], run["head"]), (7, HEAD))

    def test_coding_rerun_invalidates_both_downstream_runs_not_attempt_budgets(self):
        from tests.test_factory_scan_merge import HEAD, OPEN, receipts, review_entry

        led = {KEY: review_entry(ready_head=HEAD)}
        ok, msg = scan.spawn_stage_worker(CFG, dict(self.item, action="rerun-coding"), led)
        self.assertTrue(ok, msg)
        entry = scan.load_ledger()[KEY]
        self.assertNotIn("ready_head", entry)
        self.assertEqual(list(entry["review_runs"]), ["coding"])
        self.assertEqual((entry["review_attempt"], entry["adversary_attempt"]), (1, 1))
        self.assertEqual(scan._next_review(CFG, entry, OPEN, receipts()), "none")
        tip = "d" * 40
        fresh = receipts(tip)[0]
        fresh.update(body=fresh["body"].replace("Attempt 1", "Attempt 2"), created_at=entry["run_started_at"])
        self.assertEqual(scan._next_review(CFG, entry, dict(OPEN, headRefOid=tip), receipts() + [fresh]),
                         "coding-delivered->review")

    def test_specialty_in_merged_order_then_missing_stale_and_wrong_name(self):
        text = Path(ROOT, "config.yaml").read_text(encoding="utf-8")
        text = text.replace("    - factory-coding\n", "    - factory-coding\n    - coding-extra\n")
        text = text.replace("\npaths:\n", '\npaths:\n  extra: "{hermes_home}/skills/coding-extra"\n')
        text = text.replace("\nsync_surface:\n", "\nsync_surface:\n  skills/coding-extra: extra\n")
        cfg = scan.factory_config.parse_config_text(text)
        self.item["operator"] = {"actor": "Alice", "ts": "2026-01-01T00:00:00Z"}
        self.enterContext(patch.object(scan, "operator_check", return_value=lambda login: login == "alice"))
        blobs = {"config.yaml": text.encode()}
        for role in ("software-factory", "factory-coding", "coding-extra"):
            name = f"skills/{role}/SKILL.md"
            path = self.home / name
            path.parent.mkdir(parents=True)
            blobs[name] = (Path(ROOT, name).read_bytes() if role != "coding-extra" else
                           b"---\nname: coding-extra\ndescription: Tests\n---\nTest")
            path.write_bytes(blobs[name])
        with patch.multiple(scan, HERMES_HOME=str(self.home), _skill_source=lambda: blobs.__getitem__):
            ok, msg = scan.launch_fresh(cfg, self.item, {})
            self.assertTrue(ok, msg)
            self.assertEqual(self.calls[0][0][0][7:11], ["-s", "factory-coding", "-s", "coding-extra"])
            path.unlink()
            for failure in ("missing", "stale", "mismatched"):
                led = {}
                ok, msg = scan.launch_fresh(cfg, self.item, led)
                self.assertFalse(ok)
                self.assertIn(failure, msg)
                self.assertIn("coding-extra", msg)
                self.assertEqual(led, {})
                path.write_bytes(b"---\nname: another\n---\n")
                if failure == "stale":
                    blobs[name] = path.read_bytes()
            self.assertEqual(len(self.calls), 1)
            self.lock.assert_called_once()

    def test_invalid_selection_before_lock_and_failed_popen_rolls_back_only_fresh_lock(self):
        led = {}
        for names in (None, [], "factory-coding", ["factory-coding", "../bad"],
                      ["factory-coding", "-s"], ["factory-coding"] * 2, ["factory-coding", "unmerged"]):
            cfg = dict(CFG, stage_skills={"coding": names})
            self.assertFalse(scan.launch_fresh(cfg, self.item, led)[0])
            self.assertEqual(self.logs[-1]["status"], "fail")
        self.lock.assert_not_called()
        with patch.object(scan.subprocess, "Popen", side_effect=OSError("failed")), patch.object(scan, "release_lock") as release:
            self.assertFalse(scan.launch_fresh(CFG, self.item, led)[0])
            self.assertFalse(scan.spawn_stage_worker(CFG, dict(self.item, action="orphan-coding->respawn"), led)[0])
            release.assert_called_once_with(KEY, REPO, 1, "factory:working-coding", "coding")
        self.assertFalse(led or self.calls)


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="factory-lifecycle-")
        offline_skills(self, scan, self.tmp)
        # A real repo fixture: workers now refuse to spawn without a worktree, so the scan
        # needs a git repo to build one from (issue #6).
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "scripts"))
        with open(os.path.join(self.repo, "scripts", "alpha.py"), "w", encoding="utf-8") as fh:
            fh.write("merged\n")
        for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                     ["-c", "user.email=t@example.com", "-c", "user.name=t",
                      "commit", "-q", "-m", "base"]):
            subprocess.run(["git", "-C", self.repo, *args], capture_output=True)
        self.orig = {"REPO_ROOT": scan.REPO_ROOT, "STATE": scan.STATE, "RUNS": scan.RUNS,
                     "PROGRESS": scan.PROGRESS, "subprocess": scan.subprocess,
                     "run": scan.run, "gate_comment": scan.gate_comment,
                     "issue_events_actor_label": scan.issue_events_actor_label,
                     "add_label": scan.add_label, "log_progress": scan.log_progress,
                     "Popen": scan.subprocess.Popen, "main": scan.main,
                     "scan_issues": scan.scan_issues, "scan_projects": scan.scan_projects,
                     "resolve_locations": scan.resolve_locations, "repo_list": scan.repo_list,
                     "load_ledger": scan.load_ledger, "save_ledger": scan.save_ledger}
        scan.REPO_ROOT = self.repo
        scan.STATE = os.path.join(self.tmp, "state")
        scan.RUNS = os.path.join(self.tmp, "runs")
        scan.PROGRESS = os.path.join(self.tmp, "progress.jsonl")
        self.logs, self.gh_calls, self.popen_calls = [], [], []
        scan.subprocess = _StubSubprocess(subprocess, self.popen_calls)
        scan.log_progress = lambda ev, **kw: self.logs.append(ev)
        self.stub_gh([issue_item(1, ["factory:working-coding"])])

    def tearDown(self):
        for name, value in self.orig.items():
            if name == "subprocess":
                scan.subprocess = value
            else:
                setattr(scan, name, value)

    def stub_gh(self, issues=None, comments=None, prs=None):
        def fake_run(args, timeout=60):
            self.gh_calls.append(list(args))
            joined = " ".join(args)
            if "/comments" in joined:
                return True, (comments or [])
            if "pr list" in joined:
                return True, (prs or [])
            if "/issues" in joined:
                return True, (issues or [])
            return True, ""
        scan.run = fake_run
        scan.gate_comment = lambda *a, **k: None
        scan.issue_events_actor_label = lambda *a, **k: False
        scan.add_label = lambda *a, **k: (True, "")
        return fake_run

    def entry(self, **over):
        e = {"phase": "coding-in-flight", "lock": "factory:working-coding", "stage": "coding",
             "pid": 999999, "run_started_at": "2026-12-23T12:00:00+00:00",
             "branch": "factory-software-factory-1"}
        e.update(over)
        return e

    def footer_file(self, name):
        path = os.path.join(scan.RUNS, name)
        os.makedirs(scan.RUNS, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("worker output\n\n" + SESSION_FOOTER)
        return path

    # 1. per-stage counter: a spent spec never caps coding
    def test_legacy_run_attempt_does_not_cap_other_stages(self):
        led = {KEY: self.entry(spec_attempt=5, run_attempt=2, stage="review")}
        lines, work = scan.scan_issues(CFG, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding-in-flight orphan-coding->respawn"])
        ok, msg = scan.spawn_stage_worker(CFG, work[0], led)
        self.assertTrue(ok, msg)
        self.assertEqual(msg, "spawned coding attempt 1 pid 4242")
        self.assertEqual(led[KEY]["coding_attempt"], 1)
        self.assertEqual(led[KEY]["stage"], "coding")
        self.assertEqual(scan.next_attempt(led[KEY], "spec"), 6)

    def test_dead_worker_is_retried_without_limit_even_with_legacy_config(self):
        led = {KEY: self.entry(coding_attempt=10000, windows_pids=[999999],
                               attempt_pids={"coding-9998": 999999, "coding-9999": 999999})}
        cfg = dict(CFG, max_stage_attempts=1, run_budget=1, run_budget_overrides={"coding": 1})
        lines, work = scan.scan_issues(cfg, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding-in-flight orphan-coding->respawn"])
        ok, msg = scan.spawn_stage_worker(cfg, work[0], led)
        self.assertTrue(ok, msg)
        self.assertEqual(led[KEY]["coding_attempt"], 10001)
        self.assertEqual(led[KEY]["attempt_pids"], {"coding-10001": 4242})
        self.assertNotIn("windows_pids", led[KEY])
        self.assertNotIn("pid_state", led[KEY])
        self.assertNotIn("--run-budget", self.popen_calls[-1][0][0])

    # 3. the prompt names the worker itself and carries no gate phrase
    def test_spawn_prompt_states_worker_identity(self):
        led = {KEY: self.entry()}
        ok, msg = scan.spawn_stage_worker(CFG, {"key": KEY, "repo": REPO, "number": 1,
                                                "action": "orphan-coding->respawn",
                                                "signal": None}, led)
        self.assertTrue(ok, msg)
        prompt = os.path.join(scan.STATE, "aethen22org-software-factory-1-coding-1.prompt")
        body = open(prompt, encoding="utf-8").read()
        first = body.splitlines()[0]
        self.assertIn("You are attempt 1 for stage coding", first)
        self.assertIn("describes YOU", first)
        self.assertIn("not an in-flight competitor", first)
        for w in GATE_WORDS:
            self.assertNotIn(w, first.lower())
        self.assertNotIn("<!-- factory-bot -->", first)

    # 4. collect checks the deliverable on GitHub, not the footer alone
    def test_footer_without_deliverable_respawns(self):
        led = {KEY: self.entry(run_out=self.footer_file("aethen22org-software-factory-1-coding-1.out"))}
        lines, work = scan.scan_issues(CFG, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding-in-flight empty-coding->respawn"])
        self.stub_gh([issue_item(1, ["factory:working-coding"])],
                     prs=[{"headRefName": "factory-software-factory-1"}])
        lines, _ = scan.scan_issues(CFG, [REPO], led)
        self.assertEqual(lines, [f"{KEY} coding-in-flight collect-coding"])

    def test_quality_coding_footer_distinguishes_empty_from_unreadable(self):
        from tests.test_factory_scan_merge import OPEN

        cfg = dict(CFG, quality=CONFIG["quality"])
        footer = self.footer_file("coding.out")
        fallback = scan.run
        for state in (scan.PROBE_DEAD, scan.PROBE_UNKNOWN):
            for listing, evidence, expected in (
                    ((True, []), None, "empty-coding->respawn"),
                    ((False, "unavailable"), None, "collect-coding"),
                    ((True, "invalid"), None, "collect-coding"),
                    ((True, [OPEN]), "blocked", "empty-coding->respawn"),
                    ((True, [OPEN]), "", "collect-coding")):
                def gh(args, **kw):
                    return listing if args[:3] == ["gh", "pr", "list"] else fallback(args, **kw)

                led = {KEY: self.entry(run_out=footer, coding_attempt=1)}
                if state == scan.PROBE_UNKNOWN and evidence != "":
                    expected = "none"  # never retry or collect on ambiguous proof
                with self.subTest(state=state, listing=listing, evidence=evidence), \
                        patch.object(scan, "probe_pid", return_value=(state, "fixture")), \
                        patch.object(scan, "run", gh), \
                        patch.object(scan, "_quality_check", return_value=evidence) as check:
                    lines, work = scan.scan_issues(cfg, [REPO], led)
                    self.assertEqual(lines, [f"{KEY} coding-in-flight {expected}"])
                    self.assertEqual([it["action"] for it in work], [] if expected == "none" else [expected])
                    self.assertEqual(check.called, evidence is not None)

    # S4 makes the comment the artifact, so the body must carry the pasted spec itself
    # (#45 review-2 F16): a link or a status sentence is not delivery evidence.
    SPEC_BODY = ("## Scope\nThe item untracks logs and specs, enriches the job log with sanitized "
                 "commands and actions, moves retention and disposal into the daily review "
                 "only.\n## Acceptance criteria\nProve every spec from the comment rather than a remote path.")

    def test_spec_deliverable_is_a_bot_comment_after_the_run(self):
        led = {KEY: self.entry(stage="spec", lock="factory:working-spec", phase="spec-in-flight",
                               run_out=self.footer_file("s.out"))}
        pointer = ("Spec #1 delivered\nRead the full specification at "
                   "https://github.com/aethen22org/software-factory/issues/1\n<!-- factory-bot -->")
        self.stub_gh([issue_item(1, ["factory:working-spec"])],
                     comments=[{"body": pointer, "created_at": "2026-12-23T13:00:00Z",
                                "user": {"login": "Aethen22"}}])
        lines, _ = scan.scan_issues(CFG, [REPO], led)
        self.assertEqual(lines, [f"{KEY} spec-in-flight empty-spec->respawn"])
        self.stub_gh([issue_item(1, ["factory:working-spec"])],
                     comments=[{"body": f"Spec #1 delivered\n{self.SPEC_BODY}\n<!-- factory-bot -->",
                                "created_at": "2026-12-23T11:00:00Z",
                                "user": {"login": "Aethen22"}}])
        lines, _ = scan.scan_issues(CFG, [REPO], led)
        self.assertEqual(lines, [f"{KEY} spec-in-flight empty-spec->respawn"])
        self.stub_gh([issue_item(1, ["factory:working-spec"])],
                     comments=[{"body": f"Spec #1 delivered\n{self.SPEC_BODY}\n<!-- factory-bot -->",
                                "created_at": "2026-12-23T13:00:00Z",
                                "user": {"login": "Aethen22"}}])
        lines, _ = scan.scan_issues(CFG, [REPO], led)
        self.assertEqual(lines, [f"{KEY} spec-in-flight collect-spec"])

    def test_triage_deliverable_is_the_approval_label(self):
        led = {KEY: self.entry(stage="triage", lock="factory:working-triage",
                               phase="triage-in-flight",
                               run_out=self.footer_file("t.out"))}
        self.stub_gh([issue_item(1, ["factory:working-triage"])])
        lines, _ = scan.scan_issues(CFG, [REPO], led)
        self.assertEqual(lines, [f"{KEY} triage-in-flight empty-triage->respawn"])
        self.stub_gh([issue_item(1, ["factory:working-triage", "factory:awaiting-approval"])])
        lines, _ = scan.scan_issues(CFG, [REPO], led)
        self.assertEqual(lines, [f"{KEY} triage-in-flight collect-triage"])

    def test_review_never_respawned_from_deliverable_check(self):
        led = {KEY: self.entry(stage="review", lock="factory:working-review",
                               phase="review-in-flight", run_out=self.footer_file("r.out"))}
        self.stub_gh([issue_item(1, ["factory:working-review"])])
        lines, _ = scan.scan_issues(CFG, [REPO], led)
        self.assertEqual(lines, [f"{KEY} review-in-flight collect-review"])

    # 5. digest stays byte-stable
    def test_digest_bytes_identical(self):
        led = {KEY: self.entry()}
        a, _ = scan.scan_issues(CFG, [REPO], led)
        b, _ = scan.scan_issues(CFG, [REPO], led)
        self.assertEqual("\n".join(sorted(a)), "\n".join(sorted(b)))
        self.assertNotIn("attempt", "\n".join(a))

    # 6. gates untouched: no label writes, no comment writes from these paths
    def test_no_mutating_github_calls(self):
        led = {KEY: self.entry()}
        scan.scan_issues(CFG, [REPO], led)
        scan.spawn_stage_worker(CFG, {"key": KEY, "repo": REPO, "number": 1,
                                      "action": "orphan-coding->respawn", "signal": None}, led)
        for call in self.gh_calls:
            for verb in ("edit", "comment", "close", "create", "label"):
                self.assertNotIn(verb, call, f"mutating gh call: {call}")

    # 7. empty-collect logs a respawn with the per-stage attempt, then spawns it
    def test_empty_action_logs_respawn_and_spawns_next_attempt(self):
        led = self.entry(coding_attempt=1)   # attempt 1 finished with a footer but delivered nothing
        scan.resolve_locations = lambda: (CFG, [])
        scan.repo_list = lambda cfg: ([REPO], [])
        scan.load_ledger = lambda: {KEY: led}
        saved = {}
        scan.save_ledger = lambda value: saved.update(value)
        scan.scan_issues = lambda cfg, repos, state: (
            [f"{KEY} coding-in-flight empty-coding->respawn"],
            [{"key": KEY, "repo": REPO, "number": 1, "phase": "coding-in-flight",
              "action": "empty-coding->respawn", "approved": {}, "signal": None}])
        scan.scan_projects = lambda cfg, state: ([], [])
        scan.main()
        respawn = [l for l in self.logs if l.get("kind") == "respawn"]
        self.assertEqual(len(respawn), 1)
        self.assertEqual(respawn[0]["attempt"], 2)
        self.assertEqual(respawn[0]["error"], "footer present, deliverable missing")
        spawn = [l for l in self.logs if l.get("kind") == "spawn"]
        self.assertEqual(spawn[0]["attempt"], 2)
        self.assertEqual(saved[KEY]["coding_attempt"], 2)

    def test_factory_log_records_attempt_only_when_given(self):
        scan.subprocess = subprocess   # real child: this test runs the CLI
        prog = os.path.join(self.tmp, "cli-progress.jsonl")
        env = dict(os.environ, FACTORY_PROGRESS=prog)
        base = [sys.executable, os.path.join(ROOT, "scripts", "factory-log.py"),
                "--item", KEY, "--stage", "coding", "--status", "ok",
                "--duration", "12", "--worker", "strata"]
        subprocess.run(base + ["--attempt", "3"], env=env, check=True, capture_output=True)
        subprocess.run(base, env=env, check=True, capture_output=True)
        events = [json.loads(l) for l in open(prog, encoding="utf-8") if l.strip()]
        self.assertEqual(events[0]["attempt"], 3)
        self.assertNotIn("attempt", events[1])


    # 8. no worktree -> no spawn: the control-plane checkout is never the fallback (issue #6 F2)
    def test_spawn_refuses_when_worktree_cannot_be_created(self):
        scan.REPO_ROOT = self.tmp          # not a git repo -> git worktree add fails
        led = {KEY: self.entry()}
        ok, msg = scan.spawn_stage_worker(CFG, {"key": KEY, "repo": REPO, "number": 1,
                                                "action": "orphan-coding->respawn",
                                                "signal": None}, led)
        self.assertFalse(ok)
        self.assertIn("worktree unavailable", msg)
        self.assertEqual(self.popen_calls, [])
        self.assertIsNone(led[KEY].get("coding_attempt"))
        fails = [l for l in self.logs if l.get("kind") == "worktree"]
        self.assertEqual(len(fails), 1)
        self.assertEqual(fails[0]["status"], "fail")

    # 9. F3 (#45 review-2): collection is evidence, never disposal authority. The tick keeps
    #    the checkout - and its local-only spec - for the daily terminal-state cleanup.
    def test_collect_tick_never_disposes_the_worker_worktree(self):
        wt = os.path.join(scan.RUNS, "wt-aethen22org-software-factory-1")
        self.assertTrue(scan.ensure_worker_worktree(CFG, wt)[0])
        out = self.footer_file("aethen22org-software-factory-1-coding-1.out")
        scan.resolve_locations = lambda: (CFG, [])
        scan.repo_list = lambda cfg: ([REPO], [])
        scan.load_ledger = lambda: {KEY: self.entry(worktree=wt, run_out=out)}
        scan.save_ledger = lambda value: None
        scan.scan_issues = lambda cfg, repos, state: (
            [f"{KEY} coding-in-flight collect-coding"],
            [{"key": KEY, "repo": REPO, "number": 1, "phase": "coding-in-flight",
              "action": "collect-coding", "approved": {}, "signal": None}])
        scan.scan_projects = lambda cfg, state: ([], [])
        calls = []
        real = subprocess.run

        def spy(args, **kw):
            calls.append(list(args))
            return real(args, **kw)

        scan.subprocess.run = spy
        try:
            scan.main()
        finally:
            scan.subprocess.run = real
        self.assertTrue(os.path.isdir(wt))                     # still there, edits intact
        self.assertFalse([c for c in calls if c and c[0] == "git" and "remove" in c],
                         f"tick issued a worktree removal: {calls}")
        self.assertEqual([l for l in self.logs if l.get("kind") == "worktree"], [])

    def test_unknown_pid_needs_both_footer_and_github_proof(self):
        from tests.test_factory_scan_merge import OPEN

        self.enterContext(patch.object(scan, "probe_pid", return_value=(scan.PROBE_UNKNOWN, "unknown")))
        for stage in scan.STAGE_NAMES:
            lock = f"factory:working-{stage}"
            out = self.footer_file("unknown.out")
            entry = self.entry(stage=stage, lock=lock, run_out=out, review_attempt=1)
            for prs, delivered in (([], False), ([OPEN], stage in ("coding", "review"))):
                with self.subTest(stage=stage, delivered=delivered):
                    self.stub_gh([issue_item(1, [lock])], prs=prs)
                    lines, work = scan.scan_issues(CFG, [REPO], {KEY: entry})
                    action = f"collect-{stage}" if delivered else "none"
                    self.assertEqual(lines, [f"{KEY} {stage}-in-flight {action}"])
                    self.assertEqual(bool(work), delivered)
            with patch.object(scan, "run", return_value=(False, "read failed")):
                self.assertFalse(scan.stage_delivered(CFG, REPO, 1, stage, [], entry, strict=True))
            Path(out).write_text('Quoted "Session:" and "Resume this session" in source.\n')
            self.assertEqual(scan.scan_issues(CFG, [REPO], {KEY: entry})[1], [])

    def test_live_child_with_a_footer_is_neither_collected_nor_disposed(self):
        """F3: an unknown primary pid plus a live child must not collect, respawn or delete."""
        wt = os.path.join(scan.RUNS, "wt-aethen22org-software-factory-1")
        self.assertTrue(scan.ensure_worker_worktree(CFG, wt)[0])
        self.stub_gh([issue_item(1, ["factory:working-spec"])], comments=[])
        led = {KEY: self.entry(phase="spec-in-flight", lock="factory:working-spec", stage="spec",
                               run_out=self.footer_file("live-spec.out"), worktree=wt,
                               windows_pids=[4242], attempt_pids={"spec-1": 999999})}
        with patch.object(scan, "probe_pid",
                          lambda pid: (scan.PROBE_UNKNOWN, "winerr 5") if pid == 999999
                          else (scan.PROBE_ALIVE, "live child")):
            lines, work = scan.scan_issues(CFG, [REPO], led)
        self.assertEqual(lines, [f"{KEY} spec-in-flight none"])
        self.assertEqual(work, [])
        self.assertTrue(os.path.isdir(wt))

    # 10. spawned-run paths are normalised once at ledger write (issue #33): spawn
    # command, ledger entry and collect must read the same spelling, or a live worker
    # with an unreadable run_out is classified orphan->respawn while attempt n runs.
    # Windows-only discriminator: on POSIX mkdtemp already yields forward slashes, so the
    # assertNotIn("\\") below goes RED only on the host this bug lives on (review F4).
    def test_spawn_records_forward_slash_paths(self):
        led = {KEY: self.entry()}
        ok, msg = scan.spawn_stage_worker(CFG, {"key": KEY, "repo": REPO, "number": 1,
                                                "action": "orphan-coding->respawn",
                                                "signal": None}, led)
        self.assertTrue(ok, msg)
        run_out, wt = led[KEY]["run_out"], led[KEY]["worktree"]
        for p in (run_out, wt):
            self.assertNotIn("\\", p, f"backslash recorded: {p}")
            self.assertNotIn("//", p, f"doubled separator recorded: {p}")
        # The spawn command uses the recorded spelling too. The stub stores the
        # positional-args tuple, so the command list is pos[0].
        pos, kwargs = self.popen_calls[-1]
        cmd = pos[0]
        prompt = scan.posix_path(os.path.join(scan.STATE,
                                              "aethen22org-software-factory-1-coding-1.prompt"))
        self.assertEqual(cmd[cmd.index("--query-file") + 1], prompt)
        self.assertEqual(kwargs["cwd"], wt)
        self.assertTrue(os.path.isdir(wt))          # worktree really exists at the recorded path
        self.assertTrue(os.path.isfile(run_out))    # transcript opened at the recorded path
        prompt_body = open(prompt, encoding="utf-8").read()
        self.assertIn(f"Work only inside {wt}", prompt_body)
        # Worker writes its first line: readers consume the RECORDED value, not a guess.
        with open(run_out, "a", encoding="utf-8") as fh:
            fh.write("worker output line\n")
        self.assertFalse(scan.run_finished(led[KEY]))       # no footer yet -> in flight, not orphan
        with open(run_out, "a", encoding="utf-8") as fh:
            fh.write("\n" + SESSION_FOOTER)
        self.assertTrue(scan.run_finished(led[KEY]))        # footer -> collect, not respawn
        # F3 (#45 review-2): the tick never deletes the recorded checkout, so the path the
        # worker wrote stays valid for the daily cleanup and for a follow-up attempt.
        self.assertTrue(os.path.isdir(wt))
        # The job log line carries the same path; digest stays byte-stable (#23 C6).
        spawn = [l for l in self.logs if l.get("kind") == "spawn"]
        self.assertEqual(spawn[0]["worktree"], wt)
        a, _ = scan.scan_issues(CFG, [REPO], led)
        b, _ = scan.scan_issues(CFG, [REPO], led)
        self.assertEqual("\n".join(sorted(a)), "\n".join(sorted(b)))


if __name__ == "__main__":
    unittest.main()
