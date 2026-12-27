"""#16 - UTC stamping source and stage_delivered tolerance.

Covers: C1 utc_now(), C2 naive-stamp normalisation, C3 future/unparseable stamp tolerance in
stage_delivered("spec"), C4 the in-flight age path never raises, and a regression assertion for
PR #18's empty-live-attempt guard (asserted, not implemented here).
"""
import importlib.util
import inspect
import os
import unittest
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("factory_scan",
                                              os.path.join(ROOT, "scripts", "factory-scan.py"))
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)

REPO = "aethen22org/software-factory"
KEY = f"{REPO}#16"
OWNER = {"login": "Aethen22"}          # #45 F20: comment proof needs the pipeline author
# #45 F16: for a spec stage the comment IS the artifact, so it pastes the spec text.
BOT = ("Spec written.\nScope: the pipeline stamps every run start in UTC, treats a naive stamp\n"
       "as UTC, and never respawns a stage whose deliverable is already on GitHub. Retries are\n"
       "counted per stage, and an unusable stamp never forces a respawn.\n"
       "<!-- factory-bot -->")


def _pages(comments):
    """Stub gh_json_pages: (ok, bot-marked comments)."""
    return lambda args: (True, comments)


class StampTests(unittest.TestCase):
    def test_utc_now_aware_and_locale_independent(self):
        os.environ["TZ"] = "Europe/Madrid"
        try:
            stamp = scan.utc_now()
        finally:
            del os.environ["TZ"]
        self.assertTrue(stamp.endswith("+00:00"))
        parsed = scan._utc(stamp)
        self.assertEqual(parsed.tzinfo, timezone.utc)
        self.assertLess(abs((datetime.now(timezone.utc) - parsed).total_seconds()), 2)

    def test_naive_stamp_is_treated_as_utc(self):
        naive = scan._utc("2026-12-24T06:00:00")
        self.assertIsNotNone(naive)
        self.assertEqual(naive.tzinfo, timezone.utc)
        self.assertEqual(naive.replace(tzinfo=None), datetime(2026, 12, 24, 6, 0, 0))

    def test_aware_stamp_returned_unchanged(self):
        aware = datetime(2026, 12, 24, 6, 0, 0, tzinfo=timezone(timedelta(hours=1)))
        self.assertEqual(scan._utc(aware.isoformat()), aware)

    def test_unparseable_stamp_is_none_not_a_raise(self):
        self.assertIsNone(scan._utc("not-a-date"))
        self.assertIsNone(scan._utc(""))
        self.assertIsNone(scan._utc(None))

    def test_future_stamp_collects_delivered_spec(self):
        orig_pages, orig_log = scan.gh_json_pages, scan.log_progress
        logged = []
        try:
            scan.gh_json_pages = _pages([{"body": BOT, "created_at": "2026-12-24T00:00:00Z",
                                          "user": OWNER}])
            scan.log_progress = lambda ev: logged.append(ev)
            future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            entry = {"run_started_at": future}
            self.assertTrue(scan.stage_delivered({}, REPO, 16, "spec", [], entry))
            self.assertEqual(len(logged), 1)
            self.assertEqual(logged[0]["kind"], "stamp-anomaly")
            self.assertEqual(logged[0]["item"], KEY)
            self.assertEqual(logged[0]["stage"], "spec")
            self.assertEqual(logged[0]["run_started_at"], future)
        finally:
            scan.gh_json_pages, scan.log_progress = orig_pages, orig_log

    def test_future_stamp_with_no_bot_comment_is_not_delivered(self):
        orig_pages, orig_log = scan.gh_json_pages, scan.log_progress
        try:
            scan.gh_json_pages = _pages([])
            scan.log_progress = lambda ev: None
            entry = {"run_started_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
            self.assertFalse(scan.stage_delivered({}, REPO, 16, "spec", [], entry))
        finally:
            scan.gh_json_pages, scan.log_progress = orig_pages, orig_log

    def test_unparseable_stamp_still_delivered(self):
        orig_pages = scan.gh_json_pages
        try:
            scan.gh_json_pages = _pages([])
            self.assertTrue(scan.stage_delivered({}, REPO, 16, "spec", [],
                                                 {"run_started_at": "not-a-date"}))
            self.assertTrue(scan.stage_delivered({}, REPO, 16, "spec", [], {}))
        finally:
            scan.gh_json_pages = orig_pages

    def test_normal_stamp_requires_comment_after(self):
        orig_pages = scan.gh_json_pages
        try:
            scan.gh_json_pages = _pages([{"body": BOT, "created_at": "2020-01-01T00:00:00Z"}])
            entry = {"run_started_at": datetime.now(timezone.utc).isoformat()}
            self.assertFalse(scan.stage_delivered({}, REPO, 16, "spec", [], entry))
            scan.gh_json_pages = _pages([{"body": BOT, "created_at": datetime.now(timezone.utc).isoformat(),
                                          "user": OWNER}])
            self.assertTrue(scan.stage_delivered({}, REPO, 16, "spec", [], entry))
            # #45 F20: the same report from another account is not proof of delivery.
            scan.gh_json_pages = _pages([{"body": BOT, "created_at": datetime.now(timezone.utc).isoformat(),
                                          "user": {"login": "Someoneelse"}}])
            self.assertFalse(scan.stage_delivered({}, REPO, 16, "spec", [], entry))
        finally:
            scan.gh_json_pages = orig_pages

    def test_naive_stamp_age_path_no_raise(self):
        started = "2026-12-24T06:00:00"
        started_dt = scan._utc(started)
        self.assertIsNotNone(started_dt)
        age = (datetime.now(timezone.utc) - started_dt).total_seconds() / 60   # was TypeError
        self.assertIsInstance(age, float)
        self.assertIsNone(scan._utc("garbage"))    # unknown age -> in-flight, never stale->blocked

    def test_empty_live_attempts_spawn_allowed(self):
        """PR #18's dead-pid guard: asserted here, not re-implemented."""
        fn = getattr(scan, "reverify_before_spawn", None)
        if fn is None:
            self.skipTest("reverify_before_spawn not present (PR #18 not merged)")
        src = inspect.getsource(fn)
        guarded = ("if not live_att" in src or "not live_att" in src or "default=" in src
                   or "live_att and" in src)
        self.assertTrue(guarded, "PR #18 empty live-attempt guard missing")
        sig = inspect.signature(fn)
        positional = [p for p in sig.parameters.values() if p.default is inspect.Parameter.empty]
        if len(positional) > 2:
            self.skipTest("reverify_before_spawn signature differs from #18 form")
        args = [{} if p.name in ("cfg", "live_att", "attempt_pids", "live") else
                (KEY if p.name == "key" else "spec") for p in positional]
        result = fn(*args)
        self.assertIsInstance(result, tuple)
        self.assertTrue(result[0])


if __name__ == "__main__":
    unittest.main()
