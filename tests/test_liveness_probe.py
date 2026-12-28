"""Tests for probe_pid() / reverify_before_spawn() in scripts/factory-scan.py (issue #5).

Run from the repo root: python -m unittest discover -s tests
Win32-specific cases skip on POSIX (cases 3 and 4).
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from tests import SESSION_FOOTER
from datetime import datetime, timedelta, timezone

_IS_WIN = sys.platform.startswith("win")


def _load_scan():
    """Load scripts/factory-scan.py by path (scripts/ has no package __init__)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "scripts", "factory-scan.py")
    spec = importlib.util.spec_from_file_location("factory_scan", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fs = _load_scan()

CFG = {"gate_owner": "aethen22", "approve_comments": {}, "approve_labels": {},
       "revise_prefix": "factory: revise spec", "stale_working_minutes": 40}
KEY = "aethen22org/software-factory#5"


def _sleep_child():
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if _IS_WIN else 0
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                            creationflags=flags)


def _exit_child(code):
    return subprocess.Popen([sys.executable, "-c", f"import sys; sys.exit({code})"])


# tasklist writes OEM code-page bytes, not UTF-8: on this Spanish host the
# "no tasks match" INFO line is b"INFORMACI\xe0N..." (CP850), where byte 0xe0 is
# invalid UTF-8. With text=True under PYTHONUTF8=1 (what cron sets) the reader
# thread raises UnicodeDecodeError and stdout comes back None, so the packaged
# failsafe test errored in cron while passing under an ANSI locale.
TASKLIST_OEM_NO_MATCH = (
    b"INFORMACI\xe0N: no hay tareas ejecut\xa0ndose que coincidan con los\r\n"
    b"criterios especificados.\r\n"
)


def _tasklist_pids(raw, image="hermes.exe"):
    """Parse raw tasklist bytes -> pids for `image`; locale-safe, never raises.

    tasklist columns: IMAGE NAME, PID, SESSION NAME, SESSION #, MEM USAGE.
    Only field 1 is the pid - the Session # column is a bare integer too.
    """
    text = (raw or b"").decode("cp850", errors="replace")
    pids = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) > 1 and parts[0].lower() == image:
            try:
                pids.append(int(parts[1]))
            except ValueError:
                pass
    return pids


def _fake_working_spec_run(args, timeout=60):
    """gh stub: one issue carrying factory:working-spec, authored by the gate owner."""
    if len(args) > 2 and args[1] == "api" and any("/issues" in a for a in args):
        return True, [{"number": 5, "pull_request": None,
                       "labels": [{"name": "factory:working-spec"}],
                       "user": {"login": "aethen22"}}]
    return True, None


class ProbeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="fsf-probe-"))
        self.progress = os.path.join(self.tmp, "progress.jsonl")
        fs.PROGRESS = self.progress          # log_progress needs a writable path
        fs._LIVENESS_CHANGED.clear()

    def tearDown(self):
        fs.PROGRESS = None

    def _dup_lines(self):
        if not os.path.isfile(self.progress):
            return []
        with open(self.progress, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        return [r for r in rows if r.get("kind") == "duplicate"]

    def test_live_child_survives_the_probe(self):
        """Regression: os.kill(pid, 0) on Windows terminated children we own."""
        proc = _sleep_child()
        try:
            state, reason = fs.probe_pid(proc.pid)
            self.assertEqual(state, fs.PROBE_ALIVE, reason)
            self.assertIsNone(proc.poll())            # still running: probe killed nothing
        finally:
            proc.terminate()
            proc.wait()
        self.assertEqual(fs.probe_pid(proc.pid)[0], fs.PROBE_DEAD)

    def test_exited_pid_is_dead(self):
        proc = _exit_child(0)
        proc.wait()
        state, _reason = fs.probe_pid(proc.pid)
        self.assertEqual(state, fs.PROBE_DEAD)

    @unittest.skipUnless(_IS_WIN, "Win32: exit code diagnostics")
    def test_exit_code_1_is_dead_not_alive(self):
        proc = _exit_child(1)
        proc.wait()
        state, reason = fs.probe_pid(proc.pid)
        self.assertEqual(state, fs.PROBE_DEAD)        # verdict from the wait/fall-back state
        self.assertIn("exited code 1", reason)        # exit code is diagnostics only

    @unittest.skipUnless(_IS_WIN, "Win32: packaged hermes.exe was misread as dead")
    def test_packaged_worker_failsafe(self):
        p = subprocess.run(["tasklist", "/FI", "IMAGENAME eq hermes.exe", "/NH"],
                           capture_output=True)          # bytes: tasklist is OEM-encoded
        pids = _tasklist_pids(p.stdout)
        if not pids:
            self.skipTest("no packaged hermes.exe running")
        for pid in pids:
            state, reason = fs.probe_pid(pid)
            self.assertNotEqual(state, fs.PROBE_DEAD, f"pid {pid}: {reason}")

    def test_tasklist_parse_survives_oem_codepage(self):
        """Regression: localized tasklist output must not crash the failsafe parse."""
        self.assertEqual(_tasklist_pids(TASKLIST_OEM_NO_MATCH), [])
        self.assertEqual(_tasklist_pids(None), [])
        table = (b"hermes.exe                   26640 Console                    6"
                 b"     4.592 KB\r\n"
                 b"hermes.exe                    512 Console                    6"
                 b"     1.000 KB\r\n")
        self.assertEqual(_tasklist_pids(table), [26640, 512])
        # Session # is a bare integer too - never read as the pid.
        other = b"python.exe                   3000 Console                    6"
        self.assertEqual(_tasklist_pids(other), [])

    def test_malformed_pid_is_unknown(self):
        for bad in ("not-a-pid", 0, -1, None, True, 1.5, 2**32):
            state, reason = fs.probe_pid(bad)
            self.assertEqual(state, fs.PROBE_UNKNOWN)
            self.assertTrue(reason)

    @unittest.skipUnless(_IS_WIN, "Windows process handles")
    def test_windows_pid_absence_and_failed_probes(self):
        import _winapi as win
        import ctypes
        import file_hygiene

        self.assertEqual(fs.probe_pid(0xFFFFFFFF), (fs.PROBE_DEAD, "no such process"))
        with patch.object(win, "OpenProcess", side_effect=ctypes.WinError(5)):
            self.assertEqual(fs.probe_pid(os.getpid())[0], fs.PROBE_UNKNOWN)
            self.assertTrue(file_hygiene.in_flight({"pid": os.getpid()}))
        # Error 87 means the PID is absent only when opening a process, never when waiting.
        with patch.object(win, "WaitForSingleObject", side_effect=ctypes.WinError(87)):
            self.assertEqual(fs.probe_pid(os.getpid())[0], fs.PROBE_UNKNOWN)

    @unittest.skipUnless(_IS_WIN, "Windows process handles")
    def test_windows_wait_only_handle_suffices(self):
        import _winapi as win
        import ctypes

        real_open = win.OpenProcess

        def wait_only(access, inherit, pid):
            if access != win.SYNCHRONIZE:
                raise ctypes.WinError(5)
            return real_open(access, inherit, pid)

        proc = _exit_child(259)
        proc.wait()
        with patch.object(win, "OpenProcess", side_effect=wait_only):
            self.assertEqual(fs.probe_pid(os.getpid())[0], fs.PROBE_ALIVE)
            self.assertEqual(fs.probe_pid(proc.pid)[0], fs.PROBE_DEAD)

    def test_scan_live_pid_is_not_orphan(self):
        proc = _sleep_child()
        try:
            led = {KEY: {"pid": proc.pid, "phase": "spec-in-flight",
                         "run_started_at": datetime.now(timezone.utc).isoformat()}}
            def fake_run(args, timeout=60):
                if len(args) > 2 and args[1] == "api" and any("/issues" in a for a in args):
                    return True, [{"number": 5, "pull_request": None,
                                   "labels": [{"name": "factory:working-spec"}],
                                   "user": {"login": "aethen22"}}]
                return True, None
            old_run = fs.run
            fs.run = fake_run
            try:
                lines, work = fs.scan_issues(CFG, ["aethen22org/software-factory"], led)
            finally:
                fs.run = old_run
            self.assertEqual(lines, [f"{KEY} spec-in-flight none"])   # digest shape unchanged
            self.assertEqual(work, [])
            self.assertNotIn("orphan-spec->respawn", "\n".join(lines))
        finally:
            proc.terminate()
            proc.wait()

    def test_scan_unknown_never_respawns(self):
        spawned = []
        old_run, old_probe, old_spawn = fs.run, fs.probe_pid, fs.spawn_stage_worker
        def fake_run(args, timeout=60):
            if len(args) > 2 and args[1] == "api" and any("/issues" in a for a in args):
                return True, [{"number": 5, "pull_request": None,
                               "labels": [{"name": "factory:working-spec"}],
                               "user": {"login": "aethen22"}}]
            return True, None
        fs.run = fake_run
        fs.probe_pid = lambda pid: (fs.PROBE_UNKNOWN, "forced")
        fs.spawn_stage_worker = lambda cfg, item, led: spawned.append(item["action"]) or (True, "x")
        try:
            started = datetime.now(timezone.utc).isoformat()
            lines, _work = fs.scan_issues(CFG, ["aethen22org/software-factory"],
                                          {KEY: {"pid": 999999, "run_started_at": started}})
            self.assertEqual(lines, [f"{KEY} spec-in-flight none"])   # UNKNOWN == alive
            old = (datetime.now(timezone.utc) - timedelta(minutes=41)).isoformat()
            lines2, _work2 = fs.scan_issues(CFG, ["aethen22org/software-factory"],
                                            {KEY: {"pid": 999999, "run_started_at": old}})
            self.assertEqual(lines2, [f"{KEY} spec-in-flight none"])
            self.assertNotIn("respawn", "\n".join(lines + lines2))
            self.assertEqual(spawned, [])                             # never respawns
        finally:
            fs.run, fs.probe_pid, fs.spawn_stage_worker = old_run, old_probe, old_spawn

    def test_pre_spawn_reverify_suppresses(self):
        proc = _sleep_child()
        try:
            led = {KEY: {"pid": proc.pid, "run_attempt": 2, "phase": "coding-in-flight"}}
            ok, msg = fs.reverify_before_spawn(CFG, KEY, led, "coding")
            self.assertFalse(ok)
            self.assertIn(str(proc.pid), msg)
            self.assertEqual(led[KEY]["run_attempt"], 2)              # cap untouched
        finally:
            proc.terminate()
            proc.wait()

    def test_duplicate_pid_recorded(self):
        a, b = _sleep_child(), _sleep_child()
        try:
            led = {KEY: {"pid": b.pid, "run_attempt": 3, "phase": "coding-in-flight",
                         "attempt_pids": {"coding-2": a.pid, "coding-3": b.pid}}}
            ok, msg = fs.reverify_before_spawn(CFG, KEY, led, "coding")
            self.assertFalse(ok)
            self.assertEqual(led[KEY]["duplicate_pid"], a.pid)        # older pid kept in ledger
            self.assertEqual(led[KEY]["duplicate_stage"], "coding")
            dup = self._dup_lines()
            self.assertEqual(len(dup), 1)                             # exactly one duplicate line
            self.assertEqual(dup[0]["pid"], b.pid)
        finally:
            for p in (a, b):
                p.terminate()
                p.wait()

    @unittest.skipUnless(_IS_WIN, "Win32: exit code 259 is STILL_ACTIVE and a real exit code")
    def test_exit_code_259_is_dead_for_both_scan_and_cleanup(self):
        import file_hygiene

        proc = _exit_child(259)
        proc.wait()
        state, reason = fs.probe_pid(proc.pid)
        self.assertEqual(state, fs.PROBE_DEAD, reason)
        self.assertFalse(file_hygiene.in_flight({"pid": proc.pid}))

    def test_scan_unknown_with_footer_alone_does_not_collect(self):
        """With no wait-state verdict, a footer alone is insufficient."""
        out = os.path.join(self.tmp, "spec-1.out")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("stage done\n\n" + SESSION_FOOTER)
        old_run, old_probe = fs.run, fs.probe_pid
        fs.run = _fake_working_spec_run
        fs.probe_pid = lambda pid: (fs.PROBE_UNKNOWN, "no synchronizable handle")
        try:
            led = {KEY: {"pid": 999999, "run_started_at": datetime.now(timezone.utc).isoformat(),
                         "run_out": out}}
            lines, work = fs.scan_issues(CFG, ["aethen22org/software-factory"], led)
            self.assertEqual(lines, [f"{KEY} spec-in-flight none"])
            self.assertEqual(work, [])
            self.assertNotIn("respawn", lines[0])
        finally:
            fs.run, fs.probe_pid = old_run, old_probe

    def test_scan_inflight_duplicate_candidates(self):
        """Duplicate live pids from earlier attempts are visible while in flight."""
        a, b = _sleep_child(), _sleep_child()
        try:
            led = {KEY: {"pid": b.pid, "run_attempt": 3,
                         "run_started_at": datetime.now(timezone.utc).isoformat(),
                         "attempt_pids": {"spec-2": a.pid, "spec-3": b.pid}}}
            old_run = fs.run
            fs.run = _fake_working_spec_run
            try:
                lines, _work = fs.scan_issues(CFG, ["aethen22org/software-factory"], led)
            finally:
                fs.run = old_run
            self.assertEqual(led[KEY]["duplicate_pid"], a.pid)     # older pid recorded
            self.assertEqual(led[KEY]["duplicate_stage"], "spec")
            dup = self._dup_lines()
            self.assertEqual(len(dup), 1)                          # one duplicate line
            self.assertEqual(dup[0]["pid"], b.pid)
            self.assertEqual(lines, [f"{KEY} spec-in-flight none"])   # digest shape unchanged
        finally:
            for p in (a, b):
                p.terminate()
                p.wait()

    def test_run_finished_still_reads_mixed_separators(self):
        out = os.path.join(self.tmp, "run.out")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("work\n\n" + SESSION_FOOTER)
        entry = {"run_out": out.replace("/", "\\")}
        self.assertTrue(fs.run_finished(entry))

    # --- issue #12: attempt-based duplicates, idle-gated stale, dead-pid guard ---

    def test_one_worker_three_pids_is_not_a_duplicate(self):
        """Regression (#6): bash wrapper + hermes.exe + inner bash are ONE attempt, so a
        healthy worker must never look like several and never reach factory:escalated."""
        proc = _sleep_child()
        try:
            led = {KEY: {"pid": proc.pid, "coding_attempt": 2, "phase": "coding-in-flight",
                         "attempt_pids": {"coding-2": proc.pid},
                         "windows_pids": [proc.pid + 1, proc.pid + 2]}}
            self.assertEqual(list(fs._attempt_pids(led[KEY], "coding")), [2])
            self.assertEqual(len(fs._duplicate_attempts(led[KEY], "coding")), 1)
            self.assertEqual(fs._candidate_pids(led[KEY], "coding"),
                             [proc.pid, proc.pid + 1, proc.pid + 2])
            ok, msg = fs.reverify_before_spawn(CFG, KEY, led, "coding")
            self.assertFalse(ok)
            self.assertIn("live/unknown", msg)
            self.assertNotIn("duplicate", msg)
            self.assertEqual(self._dup_lines(), [])
            self.assertNotIn("duplicate_pid", led[KEY])
        finally:
            for p in (proc,):
                p.terminate()
                p.wait()

    def test_two_real_attempts_reported_by_attempt_number(self):
        a, b = _sleep_child(), _sleep_child()
        try:
            led = {KEY: {"pid": b.pid, "coding_attempt": 3, "phase": "coding-in-flight",
                         "attempt_pids": {"coding-2": a.pid, "coding-3": b.pid}}}
            dup = fs._duplicate_attempts(led[KEY], "coding")
            self.assertEqual(sorted(dup), [2, 3])
            ok, msg = fs.reverify_before_spawn(CFG, KEY, led, "coding")
            self.assertFalse(ok)
            self.assertIn("attempts [2, 3]", msg)          # by attempt, never by raw pid count
            self.assertEqual(led[KEY]["duplicate_pid"], a.pid)
            self.assertEqual(len(self._dup_lines()), 1)    # first occurrence: logged, not escalated
        finally:
            for p in (a, b):
                p.terminate()
                p.wait()

    def _scan_coding(self, led):
        """scan_issues() against a stubbed gh: one issue with factory:working-coding."""
        def fake_run(args, timeout=60):
            if len(args) > 2 and args[1] == "api" and any("/issues" in a for a in args):
                return True, [{"number": 5, "pull_request": None,
                               "labels": [{"name": "factory:working-coding"}],
                               "user": {"login": "aethen22"}}]
            return True, None
        old_run, old_probe = fs.run, fs.probe_pid
        fs.run = fake_run
        fs.probe_pid = lambda pid: (fs.PROBE_UNKNOWN, "no synchronizable handle")
        try:
            lines, work = fs.scan_issues(CFG, ["aethen22org/software-factory"], led)
        finally:
            fs.run, fs.probe_pid = old_run, old_probe
        return lines, work

    def _old_start(self, minutes=41):
        return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()

    def test_growing_output_is_never_stale(self):
        """Regression (#6 blocked at 40 min while its transcript grew): age alone must not block."""
        out = os.path.join(self.tmp, "coding-2.out")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("still working, no footer\n")        # no session footer -> not collected
        led = {KEY: {"pid": 999999, "run_started_at": self._old_start(), "run_out": out}}
        lines, work = self._scan_coding(led)
        self.assertEqual(lines, [f"{KEY} coding-in-flight none"])
        self.assertEqual(work, [])
        self.assertNotIn(f"stale-coding->{fs.BLOCKED}", lines[0])

    def test_idle_output_keeps_unknown_lock(self):
        out = os.path.join(self.tmp, "coding-3.out")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("last write 41 minutes ago\n")
        past = time.time() - 41 * 60
        os.utime(out, (past, past))
        led = {KEY: {"pid": 999999, "run_started_at": self._old_start(), "run_out": out}}
        self.assertEqual(self._scan_coding(led), ([f"{KEY} coding-in-flight none"], []))

    def test_missing_output_keeps_unknown_lock(self):
        led = {KEY: {"pid": 999999, "run_started_at": self._old_start(),
                     "run_out": os.path.join(self.tmp, "gone.out")}}
        self.assertEqual(self._scan_coding(led), ([f"{KEY} coding-in-flight none"], []))

    def test_unknown_probe_is_alive_not_duplicate(self):
        """A probe failure is UNKNOWN (treated alive): one attempt, no duplicate, and the
        idle gate still holds — an old-but-productive run must never be blocked."""
        proc = _sleep_child()
        old_probe = fs.probe_pid
        try:
            led = {KEY: {"pid": proc.pid, "coding_attempt": 1,
                         "run_started_at": self._old_start(),
                         "run_out": os.path.join(self.tmp, "coding-1.out"),
                         "phase": "coding-in-flight"}}
            with open(led[KEY]["run_out"], "w", encoding="utf-8") as fh:
                fh.write("output growing\n")
            fs.probe_pid = lambda pid: (fs.PROBE_UNKNOWN, "forced")
            self.assertEqual(len(fs._duplicate_attempts(led[KEY], "coding")), 1)
            ok, msg = fs.reverify_before_spawn(CFG, KEY, led, "coding")
            self.assertFalse(ok)                      # UNKNOWN treated alive
            self.assertNotIn("duplicate", msg)
            self.assertEqual(self._dup_lines(), [])
            lines, _work = self._scan_coding(led)
            self.assertEqual(lines, [f"{KEY} coding-in-flight none"])   # idle gate holds
        finally:
            fs.probe_pid = old_probe
            proc.terminate()
            proc.wait()

    def test_all_recorded_pids_dead_allows_spawn_without_exception(self):
        """Regression: every recorded pid dead -> live_att empty -> max() raised ValueError
        and killed the whole tick (observed 2026-12-24T02:04Z on #9/#10/#12)."""
        dead = _exit_child(0)
        dead.wait()
        led = {KEY: {"pid": dead.pid, "coding_attempt": 1, "phase": "coding-in-flight",
                     "attempt_pids": {"coding-1": dead.pid, "coding-2": dead.pid}}}
        ok, msg = fs.reverify_before_spawn(CFG, KEY, led, "coding")   # must not raise
        self.assertTrue(ok)
        self.assertEqual(msg, "all recorded workers dead; spawn allowed")
        self.assertEqual(self._dup_lines(), [])

    def test_same_live_pid_under_two_attempts_is_not_a_duplicate(self):
        """#12 F1: one live process recorded under two attempt numbers must count once,
        so a respawn that re-recorded the wrapper pid cannot reach factory:escalated."""
        proc = _sleep_child()
        try:
            led = {KEY: {"pid": proc.pid, "coding_attempt": 2, "phase": "coding-in-flight",
                         "attempt_pids": {"coding-1": proc.pid, "coding-2": proc.pid}}}
            self.assertEqual(len(fs._duplicate_attempts(led[KEY], "coding")), 1)
            ok, msg = fs.reverify_before_spawn(CFG, KEY, led, "coding")
            self.assertFalse(ok)
            self.assertIn("live/unknown", msg)
            self.assertNotIn("duplicate", msg)
            self.assertEqual(self._dup_lines(), [])
            self.assertNotIn("duplicate_pid", led[KEY])
        finally:
            proc.terminate()
            proc.wait()

    def test_repeat_duplicate_escalates(self):
        """#12 F4 / spec S5: the FIRST occurrence is logged, the repeat applies
        factory:escalated — the path test_two_real_attempts never exercised."""
        labelled = []
        old_add = fs.add_label
        fs.add_label = lambda repo, num, label: (labelled.append((repo, num, label)), (True, ""))[1]
        try:
            entry = {"pid": 111, "duplicate_count": 0}
            fs._record_duplicate(KEY, "coding", 111, 99, entry, CFG)
            self.assertEqual(labelled, [])                 # first: logged only
            self.assertEqual(len(self._dup_lines()), 1)
            fs._record_duplicate(KEY, "coding", 111, 99, entry, CFG)
            self.assertEqual(labelled, [("aethen22org/software-factory", "5", fs.ESCALATED)])
            self.assertEqual(entry["duplicate_count"], 2)
            self.assertEqual(len(self._dup_lines()), 2)
        finally:
            fs.add_label = old_add

    def test_malformed_attempt_key_is_dropped(self):
        """#12 F2: an unparsable suffix must not become a synthetic attempt 0."""
        led = {KEY: {"pid": None, "coding_attempt": 2,
                     "attempt_pids": {"coding-x": 12345, "coding-2": 12345}}}
        self.assertEqual(list(fs._attempt_pids(led[KEY], "coding")), [2])

    def test_no_kill_probe_outside_probe_pid(self):
        """os.kill(pid, 0) must live only inside probe_pid's POSIX branch."""
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "scripts", "factory-scan.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        idx = src.find("def probe_pid")
        before = src[:idx].count("os.kill(")
        after = src[idx:].count("os.kill(")
        self.assertEqual(before, 0)
        self.assertLessEqual(after, 1)


if __name__ == "__main__":
    unittest.main()
