"""Tests for #45 S3: job-log retention purge, ledger purge and pending prune.

Run from the repo root: python -m unittest discover -s tests
"""
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

try:
    from test_sync_runtime import ROOT, _load
except ImportError:                                  # imported as tests.test_retention_cleanup
    from tests.test_sync_runtime import ROOT, _load

hygiene = _load("file_hygiene", os.path.join(ROOT, "scripts", "file_hygiene.py"))
REPO = "aethen22org/software-factory"


def stamp(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def loc(tmp):
    return {"repo_root": os.path.join(tmp, "control"), "local_root": tmp,
            "ledger": os.path.join(tmp, "state", "ledger.json"),
            "progress": os.path.join(tmp, "logs", "progress.jsonl"),
            "state": os.path.join(tmp, "state"), "runs": os.path.join(tmp, "runs")}


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


class LogRetentionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-retention45-")
        self.l = loc(self.tmp)
        write(self.l["progress"], "\n".join([
            json.dumps({"ts": stamp(5), "kind": "tick", "actionable": False}),
            json.dumps({"ts": stamp(0), "kind": "stage", "item": f"{REPO}#1", "stage": "coding"}),
            "not json at all",
            json.dumps({"kind": "drift", "note": "no timestamp"}),
        ]) + "\n")

    def test_dry_reports_counts_and_writes_nothing(self):
        before = open(self.l["progress"], encoding="utf-8").read()
        kept, dropped = hygiene.purge_log(self.l["progress"], 1.0, apply=False)
        self.assertEqual(dropped, 1)
        self.assertEqual(kept, 3)
        self.assertEqual(open(self.l["progress"], encoding="utf-8").read(), before)

    def test_apply_drops_only_dated_old_events(self):
        kept, dropped = hygiene.purge_log(self.l["progress"], 1.0, apply=True)
        lines = open(self.l["progress"], encoding="utf-8").read().splitlines()
        self.assertEqual(dropped, 1)
        self.assertEqual(len(lines), 3)
        self.assertIn("not json at all", lines)                  # unparsable stays
        self.assertIn('"note": "no timestamp"', lines[2])        # undated stays

    def test_apply_leaves_no_temp_file(self):
        hygiene.purge_log(self.l["progress"], 1.0, apply=True)
        self.assertFalse(os.path.exists(self.l["progress"] + ".tmp"))

    def test_second_read_failure_never_replaces_log(self):
        path = Path(self.l["progress"])
        before = path.read_bytes()
        with mock.patch.object(hygiene, "filter_lines", side_effect=[([], 1), OSError("read failed")]), \
                self.assertRaises(OSError):
            hygiene.purge_log(path, 1, apply=True)
        self.assertEqual(path.read_bytes(), before)

    def test_appender_arriving_during_replace_writes_to_new_file(self):
        path = Path(self.l["progress"])
        started = threading.Event()
        written = threading.Event()
        replace = os.replace

        def append():
            started.set()
            hygiene.factory_config.append_progress(path, '{"kind":"late"}\n')
            written.set()

        worker = threading.Thread(target=append)

        def queued(source, destination):
            worker.start()
            self.assertTrue(started.wait(3))
            self.assertFalse(written.wait(.1))
            replace(source, destination)

        with mock.patch.object(os, "replace", queued):
            hygiene.purge_log(path, 1, apply=True)
        worker.join(5)
        self.assertTrue(written.is_set())
        self.assertTrue(path.read_text().endswith('{"kind":"late"}\n'))

    def test_an_append_between_the_filter_and_the_replace_survives(self):
        """The purge re-reads immediately before os.replace, so a tick appending concurrently
        is not thrown away. Simulated by making the second filter see the appended line."""
        first = hygiene.filter_lines
        fresh = json.dumps({"ts": stamp(0), "kind": "tick", "actionable": True})
        calls = []

        def patched(progress, cutoff):
            calls.append(len(calls))
            if len(calls) == 2:            # the tick appended between the two reads
                with open(progress, "a", encoding="utf-8") as fh:
                    fh.write(fresh + "\n")
            return first(progress, cutoff)

        with mock.patch.object(hygiene, "filter_lines", patched):
            kept, dropped = hygiene.purge_log(self.l["progress"], 1.0, apply=True)
        self.assertEqual(len(calls), 2)
        lines = open(self.l["progress"], encoding="utf-8").read().splitlines()
        self.assertTrue(any('"actionable": true' in line for line in lines))
        self.assertNotIn("actionable\": false", "\n".join(lines))
        self.assertEqual(len(lines), kept)


class LedgerAndPendingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-purge45-")
        self.l = loc(self.tmp)
        write(self.l["ledger"], json.dumps({
            f"{REPO}#9": {"phase": "done", "merge_sha": "a" * 40, "pid": 1,
                          "branch": "factory-software-factory-9", "coding_attempt": 2},
            f"{REPO}#10": {"phase": "coding-in-flight", "pid": 2, "coding_attempt": 3},
        }, indent=2))
        write(self.l["progress"], json.dumps({"ts": stamp(0), "kind": "tick"}) + "\n")
        write(os.path.join(self.l["state"], "pending.json"), json.dumps({
            "work": [{"key": f"{REPO}#9", "action": "collect-coding"},
                     {"key": f"{REPO}#10", "action": "spawn-coding"}],
            "spawned": [{"key": f"{REPO}#9", "ok": True}],
            "popped": [], "merges": [], "capped": [], "worktree_cleaned": []}, indent=2))

    def _plan(self, apply, pid_state="dead"):
        # Isolate state transactions; the Git and gh gates run in test_cleanup_gates.
        def state_only(loc, cfg, key, led, pending):
            hygiene.eligible(key, led[key], led, pending)
            return "", None, None, None, None, {}, None

        with mock.patch.object(hygiene, "authorized", return_value=True), \
             mock.patch.object(hygiene, "pid_state", return_value=pid_state), \
             mock.patch.object(hygiene, "_prepare", state_only):
            return hygiene.plan(self.l, {"retention_days": 1}, apply=apply)

    def test_dry_changes_the_ledger_not_at_all(self):
        before = open(self.l["ledger"], encoding="utf-8").read()
        result = self._plan(False)
        self.assertEqual(result["counts"]["ledger_purged"], 1)
        self.assertEqual(result["counts"]["pending_purged"], 2)
        self.assertEqual(open(self.l["ledger"], encoding="utf-8").read(), before)

    def test_apply_removes_terminal_entries_and_keeps_live_counters(self):
        result = self._plan(True)
        led = json.loads(open(self.l["ledger"], encoding="utf-8").read())
        self.assertEqual(list(led), [f"{REPO}#10"])
        self.assertEqual(result["counts"]["ledger_purged"], 1)
        self.assertEqual(led[f"{REPO}#10"]["coding_attempt"], 3)

    def test_a_live_or_unknown_pid_keeps_the_item(self):
        for state in ("alive", "unknown"):
            with tempfile.TemporaryDirectory() as tmp:
                l = loc(tmp)
                write(l["ledger"], json.dumps({f"{REPO}#9": {"phase": "done",
                                                             "merge_sha": "a" * 40, "pid": 7}}))
                write(l["progress"], json.dumps({"ts": stamp(0), "kind": "tick"}) + "\n")
                with mock.patch.object(hygiene, "authorized", return_value=True), \
                     mock.patch.object(hygiene, "pid_state", return_value=state):
                    result = hygiene.plan(l, {"retention_days": 1}, apply=True)
                self.assertEqual(result["counts"]["ledger_purged"], 0)
                self.assertTrue(os.path.isfile(l["ledger"]))
                self.assertIn(f"cleanup keep {REPO}#9 pid alive/unknown", result["lines"])

    def test_pending_prune_keeps_an_outstanding_handoff(self):
        path = Path(self.l["state"], "pending.json")
        data = hygiene._read(path)
        data["work"][1]["handoff"] = 4
        pending, removed = hygiene.prune_pending(data, [f"{REPO}#9"])
        self.assertEqual(removed, 2)
        self.assertEqual([w["key"] for w in pending["work"]], [f"{REPO}#10"])
        self.assertEqual(pending["spawned"], [])
        for field, values in (("work", {"handoff": 1}), ("work", {"thread_ids": ["F1"]}),
                              ("spawned", {"pid": 999}),
                              ("merges", {"windows_pids": [999]})):
            data = hygiene._read(path)
            data[field].append({"key": f"{REPO}#9", **values})
            with mock.patch.object(hygiene, "pid_state", return_value="unknown"), self.assertRaises(hygiene.Keep):
                hygiene.prune_pending(data, [f"{REPO}#9"])

    def test_new_spawn_before_lock_keeps_both_documents(self):
        led = hygiene._read(self.l["ledger"])
        pending = Path(self.l["state"], "pending.json")
        lock = hygiene.factory_config.file_lock

        def interleave(path, **kw):
            if Path(path).name == "scan.lock":
                led[f"{REPO}#9"].update(phase="coding-in-flight", pid=321, coding_attempt=4)
                hygiene.factory_config.save_json(self.l["ledger"], led)
                hygiene.factory_config.save_json(pending, {"spawned": [{"key": f"{REPO}#9", "pid": 321}]})
            return lock(path, **kw)

        with mock.patch.object(hygiene.factory_config, "file_lock", interleave):
            counts = self._plan(True)["counts"]
        self.assertEqual(counts["blocked"], 1)
        self.assertEqual(hygiene._read(self.l["ledger"]), led)
        self.assertEqual(hygiene._read(pending)["spawned"][0]["pid"], 321)

    def test_cleanup_event_carries_the_counts(self):
        event = hygiene.cleanup_event({"files_removed": 3, "blocked": 0}, "apply")
        self.assertEqual(event["kind"], "cleanup")
        self.assertIn("cleanup:files_removed=3", event["actions"])
        self.assertNotIn("cleanup:blocked=0", event["actions"])
        self.assertIn("mode=apply", event["note"])


if __name__ == "__main__":
    unittest.main()
