"""Offline handoff digest, launch and scan-lock regressions for #61."""
import io
import multiprocessing
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

from tests.test_factory_scan_merge import HEAD, OPEN, receipts, review_entry
from tests.test_liveness_probe import _exit_child, _sleep_child
from tests.test_worker_lifecycle import (CFG, CONFIG, KEY, REPO, _StubSubprocess,
                                         issue_item, offline_skills, scan)


REVIEW = "coding-delivered->review"
ADVERSARY = "review-delivered->adversary"


def _hold_scan_lock(path, locked):
    with scan.factory_config.file_lock(path):
        locked.set()
        time.sleep(2)


class HandoffTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.state = Path(tmp, "state")
        self.pending = self.state / "pending.json"
        self.lock = self.state / "scan.lock"
        self.issue = dict(issue_item(1, [scan.REVIEW_LABEL]), state="open")
        self.calls, self.rows = [], []
        offline_skills(self, scan, tmp)
        self.enterContext(patch.multiple(
            scan, STATE=str(self.state), RUNS=tmp, resolve_locations=lambda: (CFG, {}),
            repo_list=lambda cfg: ([REPO], []), run=self.gh, log_progress=self.rows.append,
            ensure_worker_worktree=lambda *a: (True, ""), _remote_head=lambda *a: HEAD,
            subprocess=_StubSubprocess(subprocess, self.calls),
            _LIVENESS_CHANGED=[], _HANDOFF_CHANGED=[], _REWRITE_CHANGED=set()))
        self.add = self.enterContext(patch.object(scan, "add_label", return_value=(True, "")))
        self.remove = self.enterContext(patch.object(scan, "remove_label"))
        self.probe = self.enterContext(patch.object(scan, "probe_pid", return_value=(scan.PROBE_DEAD, "done")))

    def gh(self, args, timeout=60):
        if args[1:3] == ["pr", "list"]:
            return True, [OPEN]
        endpoint = args[3] if "--paginate" in args else args[2]
        return True, {f"repos/{REPO}/issues": [self.issue],
                      f"repos/{REPO}/issues/1": self.issue,
                      f"repos/{REPO}/issues/1/comments": self.comments,
                      f"repos/{REPO}/issues?state=closed": []}[endpoint]

    def deliver(self, action):
        stage = "coding" if action == REVIEW else "review"
        entry = review_entry(stage=stage, attempt_pids={f"{stage}-1": 101}, windows_pids=[101, 202])
        for later in (("review", "adversary") if action == REVIEW else ("adversary",)):
            entry["review_runs"].pop(later)
            entry.pop(later + "_attempt")
        scan.save_ledger({KEY: entry})
        self.comments = receipts()[:1 if action == REVIEW else 2]
        self.rows.clear()

    def tick(self):
        with redirect_stdout(io.StringIO()) as out:
            scan.main()
        self.assertEqual(self.rows[-1]["kind"], "tick")
        self.assertFalse(self.calls)
        self.add.assert_not_called()
        self.remove.assert_not_called()
        return out.getvalue(), self.rows[-1]["digest_sha"]

    def test_only_the_last_exit_changes_the_digest_and_persists_once(self):
        for action, stage in ((REVIEW, "review"), (ADVERSARY, "adversary")):
            with self.subTest(action=action), redirect_stderr(io.StringIO()) as err:
                self.deliver(action)
                self.probe.return_value = (scan.PROBE_ALIVE, "running")
                phase = f"{KEY} review {action}"
                gate = f"{KEY} handoff {action}"
                with patch.object(scan, "save_ledger", wraps=scan.save_ledger) as save:
                    hold = self.tick()
                    self.assertEqual(hold[0], f"REPOS 1\n{gate} hold\n{phase}\n")
                    hold_saved = scan.load_ledger()
                    self.assertEqual(hold_saved[KEY]["handoff_state"], "hold")
                    for _ in range(2):
                        lines, _work = scan.scan_issues(CFG, [REPO], scan.load_ledger())
                        self.assertEqual(lines, [phase, gate + " hold"])
                    self.assertEqual(self.tick(), hold)
                    self.probe.side_effect = lambda pid: (scan.PROBE_DEAD if pid == 101 else scan.PROBE_UNKNOWN, "?")
                    self.assertEqual(self.tick(), hold)
                    original = self.pending.read_bytes()
                    self.assertEqual(scan.launch_pending(CFG, KEY, action),
                                     (False, "worker process live/unknown; spawn suppressed"))
                    self.assertEqual(self.pending.read_bytes(), original)
                    self.probe.side_effect = None
                    self.probe.return_value = (scan.PROBE_DEAD, "exited")
                    ready = self.tick()
                    self.assertEqual(ready[0], hold[0].replace(" hold\n", " ready\n"))
                    self.assertNotEqual(ready[1], hold[1])
                    ready_saved = scan.load_ledger()
                    self.assertEqual(ready_saved[KEY]["handoff_state"], "ready")
                    self.assertEqual(self.tick(), ready)
                    self.assertEqual(save.call_args_list, [call(hold_saved), call(ready_saved)])
                    self.assertEqual(scan.load_ledger(), ready_saved)
                self.assertEqual([row for row in self.rows if row["kind"] == "handoff"], [
                    {"kind": "handoff", "item": KEY, "stage": stage, "state": state, "worker": "none"}
                    for state in ("hold", "ready")])
                self.assertEqual(err.getvalue().splitlines(),
                                 [f"HANDOFF {KEY} {action} {s}" for s in ("hold", "ready")])

    def test_ready_is_not_permission_and_the_attempt_can_only_launch_once(self):
        for action in (REVIEW, ADVERSARY):
            with self.subTest(action=action):
                self.deliver(action)
                self.assertIn(f"{KEY} handoff {action} ready", self.tick()[0])
                original = self.pending.read_bytes()
                self.probe.return_value = (scan.PROBE_UNKNOWN, "unreadable after tick")
                self.assertFalse(scan.launch_pending(CFG, KEY, action)[0])
                self.assertEqual(self.pending.read_bytes(), original)
                self.add.assert_not_called()
                self.remove.assert_not_called()
                self.assertFalse(self.calls)
                self.probe.return_value = (scan.PROBE_DEAD, "exited")
                ok, msg = scan.launch_pending(CFG, KEY, action)
                self.assertTrue(ok, msg)
                self.assertEqual(scan.launch_pending(CFG, KEY, action), (False, "not an outstanding handoff"))
                self.pending.write_bytes(original)
                self.assertEqual(scan.launch_pending(CFG, KEY, action), (False, "pending request changed or unverifiable"))
                self.assertEqual(len(self.calls), 1)
                self.add.assert_called_once_with(REPO, 1, "factory:working-" + scan.stage_from_action(action))
                self.calls.clear()
                self.add.reset_mock()

    def test_only_operator_drafts_get_a_card_handoff(self):
        cfg = dict(CFG, owners={"org": "org"})
        cards = [{"type": "DRAFT_ISSUE", "id": login, "creator": {"login": login}}
                 for login in ("Aethen22", "outside")]
        board = {"number": 1, "items": {"nodes": cards}}
        data = {"data": {"organization": {"projectsV2": {"nodes": [board]}}}}
        key = "project:org/1/card/Aethen22"
        led = {}
        with patch.object(scan, "graphql", return_value=(True, data)):
            lines, work = scan.scan_projects(cfg, led)
            self.assertEqual(lines, [f"{key} queued DRAFT_ISSUE", f"{key} handoff triage-new-repo ready",
                                     "project:org/1/card/outside queued DRAFT_ISSUE"])
            self.assertEqual([item["key"] for item in work], [key])
            self.probe.assert_not_called()
            led[key]["pid"] = 101
            self.probe.return_value = (scan.PROBE_ALIVE, "running")
            self.assertEqual(scan.scan_projects(cfg, led)[0][1], f"{key} handoff triage-new-repo hold")
        self.assertEqual([row["stage"] for row in self.rows], ["triage", "triage"])

    def test_periodic_scan_does_not_wait_but_one_shot_waits_and_launches(self):
        self.deliver(REVIEW)
        self.tick()
        ctx = multiprocessing.get_context("spawn")
        locked = ctx.Event()
        child = ctx.Process(target=_hold_scan_lock, args=(self.lock, locked))
        child.start()
        try:
            self.assertTrue(locked.wait(10))
            start = time.monotonic()
            with self.assertRaises(BlockingIOError):
                scan.cli([])
            self.assertLess(time.monotonic() - start, 0.5)
            self.assertFalse(self.calls)
            start = time.monotonic()
            self.assertEqual(scan.cli(["--launch-pending", KEY, REVIEW]), 0)
            self.assertGreaterEqual(time.monotonic() - start, 1)
            self.assertEqual(len(self.calls), 1)
        finally:
            child.join(10)
        self.assertEqual(child.exitcode, 0)

    def test_launch_reloads_the_attempt_after_an_overlapping_tick(self):
        self.deliver(REVIEW)
        self.tick()
        original = self.pending.read_bytes()
        with ExitStack() as tick:
            tick.enter_context(scan.factory_config.file_lock(self.lock))

            def finish_tick(seconds):
                # The other writer spent this attempt but left a stale pending file.
                led = scan.load_ledger()
                led[KEY]["review_attempt"] = 1
                scan.save_ledger(led)
                tick.close()

            with patch.object(scan.factory_config.time, "sleep", side_effect=finish_tick) as sleep, \
                    redirect_stderr(io.StringIO()) as err:
                self.assertEqual(scan.cli(["--launch-pending", KEY, REVIEW]), 1)
            sleep.assert_called_once()
        self.assertIn("pending request changed or unverifiable", err.getvalue())
        self.assertEqual(self.pending.read_bytes(), original)
        self.assertFalse(self.calls)
        self.add.assert_not_called()
        self.remove.assert_not_called()

    def test_expiry_leaves_the_ready_request_for_a_later_launch(self):
        self.deliver(REVIEW)
        ready = self.tick()
        original = self.pending.read_bytes()
        root = self.state.parent
        cfg = root / "config.yaml"
        cfg.write_text("gate_owner: test\nhandoff_lock_wait_seconds: 0.1\n", encoding="utf-8")
        env = dict(os.environ, FACTORY_CONFIG=str(cfg), FACTORY_REPO=str(root), FACTORY_LEDGER=scan.LEDGER,
                   FACTORY_PROGRESS=str(root / "progress.jsonl"), HERMES_HOME=str(root), PATH=str(root))
        with scan.factory_config.file_lock(self.lock):
            result = subprocess.run([sys.executable, scan.__file__, "--launch-pending", KEY, REVIEW],
                                    env=env, cwd=root, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stderr, r"HANDOFF-FAILED .*(scan\.lock|timed out|lock busy)")
        self.assertEqual(self.pending.read_bytes(), original)
        self.assertEqual(self.tick(), ready)
        self.assertEqual(scan.cli(["--launch-pending", KEY, REVIEW]), 0)
        self.assertEqual(len(self.calls), 1)


class VerdictAndLockTest(unittest.TestCase):
    def test_probe_each_distinct_pid_and_fail_closed(self):
        entry = {"pid": 11, "attempt_pids": {"coding-1": 11, "coding-2": 22}, "windows_pids": [33, 22]}
        with patch.object(scan, "probe_pid", return_value=(scan.PROBE_ALIVE, "running")) as probe:
            self.assertEqual(scan._handoff_verdict(entry), "hold")
            self.assertEqual(probe.call_args_list, [call(11), call(22), call(33)])
            probe.side_effect = OSError("unavailable")
            self.assertEqual(scan._handoff_verdict(entry), "hold")
        self.assertEqual(scan._handoff_verdict({"attempt_pids": [1]}), "hold")
        self.assertEqual(scan._handoff_verdict({}), "ready")

    def test_real_child_exit_releases_the_same_entry(self):
        dead = _exit_child(0)
        dead.wait()
        live = _sleep_child()
        entry = {"pid": dead.pid, "windows_pids": [live.pid]}
        try:
            self.assertEqual(scan._handoff_verdict(entry), "hold")
            self.assertIsNone(live.poll())
        finally:
            live.terminate()
            live.wait()
        self.assertEqual(scan._handoff_verdict(entry), "ready")

    def test_lock_wait_configuration(self):
        self.assertEqual(CONFIG["handoff_lock_wait_seconds"], 10)
        self.assertEqual(scan._handoff_lock_wait({}), 10)
        for value, expected in ((None, 10), ("bad", 10), (True, 10), (False, 10), (-1, 10),
                                ("nan", 10), (0, 0), ("1.5", 1.5), (121, 120), (10**400, 120)):
            with self.subTest(value=value):
                self.assertEqual(scan._handoff_lock_wait({"handoff_lock_wait_seconds": value}), expected)

    def test_timeout_overrides_wait_and_bounds_retries_on_one_handle(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()), "scan.lock")
        target = "msvcrt.locking" if os.name == "nt" else "fcntl.flock"
        with patch(target, side_effect=OSError("busy")) as acquire, patch.object(scan.factory_config, "time") as clock:
            clock.monotonic.return_value = 0
            clock.sleep.side_effect = lambda seconds: setattr(clock.monotonic, "return_value",
                                                             clock.monotonic() + seconds)
            with self.assertRaises(BlockingIOError), scan.factory_config.file_lock(path, wait=True, timeout=0):
                self.fail("acquired busy lock")
            acquire.assert_called_once()
            clock.sleep.assert_not_called()
            acquire.reset_mock()
            with self.assertRaises(BlockingIOError), scan.factory_config.file_lock(path, wait=True, timeout=0.25):
                self.fail("acquired busy lock")
            self.assertEqual(acquire.call_args_list, [acquire.call_args] * 2)
            self.assertEqual(clock.sleep.call_count, 2)
            self.assertEqual(clock.sleep.call_args_list[0], call(0.2))
            self.assertAlmostEqual(clock.sleep.call_args.args[0], 0.05)


if __name__ == "__main__":
    unittest.main()
