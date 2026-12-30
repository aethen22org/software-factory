"""Tests for issue #10: runtime config discovery.

The defect: every factory script derived its repo root from its own directory and accepted ANY
existing config.yaml, so a runtime copy under $HERMES_HOME read Hermes' own config (no owners) ->
REPOS 2, zero items, empty gate maps, state/logs outside the control plane.

Reuses the fake-repo / fake-runtime fixtures in tests/test_sync_runtime.py (git, make_repo,
sync_env, run_sync, dec, _load). No network, no writes to the real Hermes runtime.

Run from the repo root: python -m unittest discover -s tests
"""
import os
import shutil
import tempfile
import unittest

try:
    from test_sync_runtime import ROOT, _load, dec, git, make_repo, run_sync, sync_env
except ImportError:                                  # imported as tests.test_config_discovery
    from tests.test_sync_runtime import ROOT, _load, dec, git, make_repo, run_sync, sync_env

SCRIPTS = os.path.join(ROOT, "scripts")
SYNC_SCRIPT = os.path.join(SCRIPTS, "sync-runtime.py")
SCAN_SCRIPT = os.path.join(SCRIPTS, "factory-scan.py")
LOG_SCRIPT = os.path.join(SCRIPTS, "factory-log.py")
REVIEW_SCRIPT = os.path.join(SCRIPTS, "daily-review.py")
MARKER = "factory-config.yaml"


def np(p):
    """Compare paths with forward slashes: config values are written that way, joins are native."""
    return os.path.normpath(p).replace("\\", "/")


def read_bytes(p):
    """Read bytes with the handle closed (open(...).read() leaks a ResourceWarning)."""
    with open(p, "rb") as fh:
        return fh.read()


HERMES_CFG = "model: gyro-gyro-s\nconfig_version: 2\n"
REPO = "aethen22org/software-factory"
KEY = f"{REPO}#1"


def factory_cfg(tmp, repo_name="repo"):
    """A config that passes the acceptance rule and points every path at the throwaway repo.

    The {key} placeholders are literal text here (not f-string interpolation): _expand fills
    them at runtime in dependency order.
    """
    lines = [
        "owners:",
        "  personal: aethen22",
        "  org: aethen22org",
        "gate_owner: aethen22",
        'local_root: "' + tmp + '"',
        "paths:",
        '  repo_root: "{local_root}/' + repo_name + '"',
        '  hermes_home: "{local_root}/hermes"',
        '  config: "{repo_root}/config.yaml"',
        '  ledger: "{repo_root}/state/ledger.json"',
        '  progress: "{repo_root}/logs/progress.jsonl"',
        '  state: "{repo_root}/state"',
        '  runs: "{repo_root}/runs"',
        '  runtime_scripts: "{hermes_home}/scripts"',
        "approve_labels:",
        "  triage: factory:approve-triage",
        "working_labels:",
        "  coding: factory:working-coding",
    ]
    return "\n".join(lines) + "\n"


class env_clean(unittest.TestCase):
    """Base that isolates the FACTORY_*/HERMES_HOME overrides for in-process discovery."""

    KEYS = ("FACTORY_REPO", "FACTORY_CONFIG", "FACTORY_LEDGER", "FACTORY_PROGRESS",
            "FACTORY_RUNS", "FACTORY_STATE", "HERMES_HOME")

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-cfg10-")
        self.saved = {k: os.environ.get(k) for k in self.KEYS}
        for k in self.KEYS:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def copy_scripts(self, dst, names=("factory-scan.py", "factory-log.py", "daily-review.py",
                                      "sync-runtime.py", "factory_config.py", "runtime_surface.py")):
        os.makedirs(dst, exist_ok=True)
        for n in set(names) | {"log_enrich.py", "runtime_surface.py"}:
            shutil.copy(os.path.join(SCRIPTS, n), os.path.join(dst, n))
        return dst

    def load(self, name, path):
        return _load(name, path)


class RuntimeNonFactoryConfigTest(env_clean):
    def test_hermes_config_is_rejected_and_repo_scope_wins(self):
        """The runtime copy must not resolve scope from Hermes' own config.yaml."""
        home = os.path.join(self.tmp, "hermes")
        rt = self.copy_scripts(os.path.join(home, "scripts"))
        with open(os.path.join(home, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(HERMES_CFG)
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(repo, "logs"), exist_ok=True)
        os.makedirs(os.path.join(repo, "state"), exist_ok=True)
        with open(os.path.join(repo, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(factory_cfg(self.tmp))
        # What sync-runtime.py now generates beside the runtime scripts.
        shutil.copy(os.path.join(repo, "config.yaml"), os.path.join(rt, MARKER))

        scan = self.load("scan_fake_home", os.path.join(rt, "factory-scan.py"))
        cfg, paths = scan.resolve_locations()
        self.assertEqual(np(scan.CONFIG), np(os.path.join(rt, MARKER)))
        self.assertEqual(cfg.get("owners", {}).get("org"), "aethen22org")
        self.assertEqual(cfg.get("owners", {}).get("personal"), "aethen22")
        self.assertTrue(cfg.get("approve_labels"))
        self.assertTrue(cfg.get("working_labels"))
        self.assertEqual(np(paths["repo_root"]), np(repo))
        self.assertTrue(np(paths["progress"]).startswith(np(repo)))
        self.assertTrue(np(paths["state"]).startswith(np(repo)))
        self.assertFalse(np(paths["progress"]).startswith(np(home)))
        self.assertFalse(os.path.exists(os.path.join(home, "logs", "progress.jsonl")))
        self.assertFalse(os.path.exists(os.path.join(home, "state", "ledger.json")))

    def test_marker_that_fails_the_predicate_is_rejected_and_search_continues(self):
        """Spec §2: an existing candidate that is not a factory config is rejected, not accepted.

        The marker sits beside the runtime scripts with Hermes' own keys, so discovery must fall
        through to <derived repo root>/config.yaml — this is the only case that exercises the
        reject-and-continue rule with the marker present.
        """
        d = os.path.join(self.tmp, "runtime")
        rt = self.copy_scripts(d, names=("factory-scan.py", "factory_config.py"))
        with open(os.path.join(rt, MARKER), "w", encoding="utf-8") as fh:
            fh.write(HERMES_CFG)
        with open(os.path.join(self.tmp, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(factory_cfg(self.tmp))
        scan = self.load("scan_marker_non_factory", os.path.join(rt, "factory-scan.py"))
        cfg, _paths = scan.resolve_locations()
        self.assertEqual(np(scan.CONFIG), np(os.path.join(self.tmp, "config.yaml")))
        self.assertEqual(cfg.get("gate_owner"), "aethen22")
        self.assertEqual(cfg.get("owners", {}).get("org"), "aethen22org")

    def test_rejected_candidate_reason_appears_in_the_raise_message(self):
        """Spec §2 last bullet: rejected-but-present paths carry the reason."""
        d = os.path.join(self.tmp, "runtime")
        rt = self.copy_scripts(d, names=("factory-scan.py", "factory_config.py"))
        with open(os.path.join(rt, MARKER), "w", encoding="utf-8") as fh:
            fh.write(HERMES_CFG)
        scan = self.load("scan_reject_reason", os.path.join(rt, "factory-scan.py"))
        with self.assertRaises(FileNotFoundError) as ctx:
            scan.resolve_locations()
        msg = str(ctx.exception).replace("\\", "/")
        self.assertIn(f"{np(os.path.join(rt, MARKER))} (not a factory config:"
                      " no owners/gate_owner)", msg)
        self.assertIn(np(os.path.join(self.tmp, "config.yaml")), msg)

    def test_factory_repo_env_that_is_not_a_factory_config_falls_through_to_the_marker(self):
        """§3 item 2 rejects a non-factory repo config; the marker candidate then wins."""
        d = os.path.join(self.tmp, "runtime")
        rt = self.copy_scripts(d, names=("factory-scan.py", "factory_config.py"))
        repo = os.path.join(self.tmp, "hermes-like")
        os.makedirs(repo, exist_ok=True)
        with open(os.path.join(repo, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(HERMES_CFG)
        with open(os.path.join(rt, MARKER), "w", encoding="utf-8") as fh:
            fh.write(factory_cfg(self.tmp, repo_name="repo"))
        os.environ["FACTORY_REPO"] = repo
        scan = self.load("scan_env_repo_non_factory", os.path.join(rt, "factory-scan.py"))
        cfg, _paths = scan.resolve_locations()
        self.assertEqual(np(scan.CONFIG), np(os.path.join(rt, MARKER)))
        self.assertEqual(cfg.get("gate_owner"), "aethen22")

    def test_scan_and_log_write_inside_the_repo_not_the_fake_home(self):
        home = os.path.join(self.tmp, "hermes")
        rt = self.copy_scripts(os.path.join(home, "scripts"))
        with open(os.path.join(home, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(HERMES_CFG)
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo, exist_ok=True)
        with open(os.path.join(repo, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(factory_cfg(self.tmp))
        shutil.copy(os.path.join(repo, "config.yaml"), os.path.join(rt, MARKER))
        review = self.load("review_fake_home", os.path.join(rt, "daily-review.py"))
        progress = review.resolve_progress()
        self.assertEqual(np(progress), np(os.path.join(repo, "logs", "progress.jsonl")))
        log = self.load("log_fake_home", os.path.join(rt, "factory-log.py"))
        self.assertEqual(np(log.resolve_progress()), np(progress))


class MissingConfigTest(env_clean):
    def test_every_module_raises_naming_every_candidate(self):
        rt = self.copy_scripts(os.path.join(self.tmp, "orphan", "scripts"))
        for name, entry in (("scan_missing", "factory-scan.py"),
                            ("log_missing", "factory-log.py"),
                            ("review_missing", "daily-review.py"),
                            ("sync_missing", "sync-runtime.py")):
            mod = self.load(name, os.path.join(rt, entry))
            call = mod.resolve_locations if entry in ("factory-scan.py", "sync-runtime.py") \
                else mod.resolve_progress
            with self.assertRaises(FileNotFoundError) as ctx:
                call()
            msg = str(ctx.exception)
            self.assertIn("factory config not found", msg)
            self.assertIn(os.path.join(rt, MARKER).replace("\\", "/"),
                          msg.replace("\\", "/"))          # marker named in the message
            self.assertIn(os.path.join(self.tmp, "orphan", "config.yaml").replace("\\", "/"),
                          msg.replace("\\", "/"))


class MarkerWinsTest(env_clean):
    def test_marker_wins_with_no_env_vars(self):
        d = os.path.join(self.tmp, "runtime")
        rt = self.copy_scripts(d, names=("factory-scan.py", "factory_config.py"))
        with open(os.path.join(rt, MARKER), "w", encoding="utf-8") as fh:
            fh.write(factory_cfg(self.tmp))
        scan = self.load("scan_marker_only", os.path.join(rt, "factory-scan.py"))
        cfg, _paths = scan.resolve_locations()
        self.assertEqual(np(scan.CONFIG), np(os.path.join(rt, MARKER)))
        self.assertEqual(cfg.get("gate_owner"), "aethen22")


class EnvPrecedenceTest(env_clean):
    def test_trailing_separators_are_trimmed_before_expanding_children(self):
        sync = self.load("sync_paths", SYNC_SCRIPT)
        cfg = {"local_root": "C:/src///", "paths": {
            "repo_root": "{local_root}/repo/", "state": "{repo_root}/state/",
            "runs": "{repo_root}/runs", "hermes_home": "D:/profile\\",
            "skill_dir": "{hermes_home}/skills/software-factory/",
            "spec_skill_dir": "{hermes_home}/skills/factory-spec/",
            "factory_runtime": "{hermes_home}/runtime/software-factory/",
            "runtime_scripts": "{hermes_home}/scripts/"}}
        paths = sync.resolve_locations(cfg)
        self.assertEqual(paths["local_root"], "C:/src")
        self.assertEqual(paths["repo_root"], "C:/src/repo")
        self.assertEqual(paths["state"], "C:/src/repo/state")
        self.assertEqual(paths["destinations"]["scripts"], "D:/profile/scripts")
        self.assertEqual(paths["destinations"]["skills/software-factory"], "D:/profile/skills/software-factory")
        self.assertEqual(paths["spec_skill_dir"], "D:/profile/skills/factory-spec")
        self.assertEqual(paths["factory_runtime"], "D:/profile/runtime/software-factory")
        for suffix in ("/", "\\", "/\\/"):
            os.environ["FACTORY_REPO"] = "D:/work" + suffix
            os.environ["HERMES_HOME"] = "D:/home" + suffix
            paths = sync.resolve_locations(cfg)
            self.assertEqual(paths["repo_root"], "D:/work")
            self.assertEqual(paths["runs"], "D:/work/runs")
            self.assertEqual(paths["hermes_home"], "D:/home")
            self.assertEqual(paths["runtime_scripts"], "D:/home/scripts")

    def test_filesystem_roots_and_untrusted_path_components_survive_expansion(self):
        sync = self.load("sync_path_roots", SYNC_SCRIPT)
        os.environ["HERMES_HOME"] = "D:/profile"
        for root in ("/", "C:/", "D:\\", "\\\\host\\share\\"):
            os.environ["FACTORY_REPO"] = root
            paths = sync.resolve_locations({"paths": {"state": "{repo_root}/state"}})
            self.assertEqual(paths["repo_root"], root)
            self.assertEqual(paths["state"], root + "state")
        paths = sync.resolve_locations({"paths": {"runtime_scripts": "{hermes_home}/../outside/",
                                                  "template": "{hermes_home}/sample.txt/",
                                                  "progress": "{hermes_home}/progress.jsonl/"},
                                        "sync_surface": {"sample.txt": "template"}})
        self.assertTrue(paths["runtime_scripts"].endswith("/../outside"))
        self.assertEqual(paths["destinations"]["sample.txt"], "D:/profile/sample.txt/")
        self.assertEqual(paths["progress"], "D:/profile/progress.jsonl/")

    def test_scanner_log_and_daily_review_use_the_same_trimmed_paths(self):
        os.environ["FACTORY_CONFIG"] = path = os.path.join(self.tmp, "config.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(factory_cfg("C:/src///", "repo/"))
        scan = self.load("scan_trimmed", SCAN_SCRIPT)
        log = self.load("log_trimmed", LOG_SCRIPT)
        review = self.load("review_trimmed", REVIEW_SCRIPT)
        for override, expected in ((None, "C:/src/repo"), ("D:/work\\", "D:/work")):
            if override:
                os.environ["FACTORY_REPO"] = override
            paths = scan._resolve_paths(scan.parse_config(path))
            self.assertEqual(paths["repo_root"], expected)
            self.assertEqual(paths["state"], expected + "/state")
            for progress in (paths["progress"], log.resolve_progress(), review.resolve_progress()):
                self.assertEqual(progress, expected + "/logs/progress.jsonl")

    def test_surface_paths_expand_from_overrides_and_runtime_marker(self):
        rt = self.copy_scripts(os.path.join(self.tmp, "hermes", "scripts"))
        with open(os.path.join(self.tmp, "hermes", "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(HERMES_CFG)
        with open(os.path.join(rt, MARKER), "w", encoding="utf-8") as fh:
            fh.write("gate_owner: aethen22\npaths:\n  repo_root: wrong\n  hermes_home: wrong\n"
                     "  template: '{definitions}/.env.example'\n  definitions: '{hermes_home}/runtime/software-factory'\n"
                     "  live_config: '{hermes_home}/config.yaml'\n  live_jobs: '{hermes_home}/cron/jobs.json'\n"
                     "sync_surface:\n  .env.example: template\nassert_surface:\n  runtime/job.yaml: live_jobs\n")
        os.environ["FACTORY_REPO"] = repo = os.path.join(self.tmp, "workspace")
        os.environ["HERMES_HOME"] = home = os.path.join(self.tmp, "profile")
        sync = self.load("sync_marker_paths", os.path.join(rt, "sync-runtime.py"))
        paths = sync.resolve_locations()
        self.assertEqual(np(paths["destinations"][".env.example"]), np(home) + "/runtime/software-factory/.env.example")
        self.assertEqual(np(paths["progress"]), np(repo) + "/logs/progress.jsonl")
        self.assertEqual(np(paths["live_config"]), np(home) + "/config.yaml")
        self.assertEqual(np(paths["live_jobs"]), np(home) + "/cron/jobs.json")
        self.assertEqual(paths["assert_surface"], [("runtime/job.yaml", "live_jobs")])
        self.assertEqual(sync.factory_config.assert_surface({}), [])
        self.assertEqual(sync.factory_config.assert_surface({"assert_surface": {}}), [])
        with self.assertRaisesRegex(ValueError, "unresolved placeholder"):
            sync.resolve_locations({"paths": {"a": "{no_such_key}/child"}})

    def test_factory_config_env_beats_the_marker(self):
        d = os.path.join(self.tmp, "runtime")
        rt = self.copy_scripts(d, names=("factory-scan.py", "factory_config.py"))
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo, exist_ok=True)
        with open(os.path.join(repo, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(factory_cfg(self.tmp) + "marker_rank: low\n")
        with open(os.path.join(rt, MARKER), "w", encoding="utf-8") as fh:
            fh.write(factory_cfg(self.tmp))
        os.environ["FACTORY_CONFIG"] = os.path.join(repo, "config.yaml")
        scan = self.load("scan_env_cfg", os.path.join(rt, "factory-scan.py"))
        cfg, _paths = scan.resolve_locations()
        self.assertEqual(np(scan.CONFIG), np(os.path.join(repo, "config.yaml")))
        self.assertEqual(cfg.get("marker_rank"), "low")

    def test_factory_config_env_pointing_at_a_non_factory_config_raises(self):
        """An operator override must not silently re-create the defect."""
        d = os.path.join(self.tmp, "runtime")
        rt = self.copy_scripts(d, names=("factory-scan.py", "factory_config.py"))
        with open(os.path.join(rt, MARKER), "w", encoding="utf-8") as fh:
            fh.write(factory_cfg(self.tmp))
        bad = os.path.join(d, "hermes-style.yaml")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write(HERMES_CFG)
        os.environ["FACTORY_CONFIG"] = bad
        scan = self.load("scan_env_bad", os.path.join(rt, "factory-scan.py"))
        with self.assertRaises(FileNotFoundError) as ctx:
            scan.resolve_locations()
        self.assertIn(bad.replace("\\", "/"), str(ctx.exception).replace("\\", "/"))
        self.assertIn("owners", str(ctx.exception))

    def test_factory_repo_env_resolves_repo_config(self):
        d = os.path.join(self.tmp, "runtime")
        rt = self.copy_scripts(d, names=("factory-scan.py", "factory_config.py"))
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo, exist_ok=True)
        with open(os.path.join(repo, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(factory_cfg(self.tmp))
        os.environ["FACTORY_REPO"] = repo
        scan = self.load("scan_env_repo", os.path.join(rt, "factory-scan.py"))
        cfg, paths = scan.resolve_locations()
        self.assertEqual(np(scan.CONFIG), np(os.path.join(repo, "config.yaml")))
        self.assertEqual(np(paths["repo_root"]), np(repo))


class SyncMarkerTest(env_clean):
    def test_sync_generates_the_marker_and_is_byte_stable(self):
        repo = make_repo(self.tmp)
        tmp = self.tmp
        blob = git(repo, "show", "origin/main:config.yaml")
        p, _env = run_sync(repo, tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        rt = os.path.join(tmp, "hermes", "scripts")
        marker = os.path.join(rt, MARKER)
        self.assertTrue(os.path.isfile(marker))
        self.assertEqual(read_bytes(marker), (blob + "\n").encode("utf-8"))

        env = sync_env(repo, tmp)
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        sync_mod = self.load("sync_marker_check", SYNC_SCRIPT)
        first = sync_mod.sync(check_only=True)      # --check is a report, never a refusal
        self.assertNotIn(first["marker"], ("drift", "missing"))
        os.environ.clear()
        os.environ.update({k: v for k, v in saved.items() if v is not None})

    def test_second_sync_copies_zero_files_and_leaves_the_marker_untouched(self):
        repo = make_repo(self.tmp)
        run_sync(repo, self.tmp)          # first sync installs scripts + marker
        marker = os.path.join(self.tmp, "hermes", "scripts", MARKER)
        before = read_bytes(marker)
        p, _env = run_sync(repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertEqual(dec(p.stdout).strip(),
                         "synced nothing (runtime already matches the merged default branch)")
        self.assertEqual(read_bytes(marker), before)      # byte-identical, no churn
        p2, _env2 = run_sync(repo, self.tmp, ["--check"])
        out = dec(p2.stdout)
        self.assertIn("DRIFT none", out)
        self.assertNotIn("MARKER-DRIFT", out)
        self.assertNotIn("MARKER-MISSING", out)
        self.assertNotIn("STRAY-RUNTIME", out)

    def test_marker_drift_and_missing_are_reports_not_refusals(self):
        repo = make_repo(self.tmp)
        run_sync(repo, self.tmp)
        marker = os.path.join(self.tmp, "hermes", "scripts", MARKER)
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write("hand-edited\n")
        p, _env = run_sync(repo, self.tmp, ["--check"])
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertIn("MARKER-DRIFT", dec(p.stdout))
        os.remove(marker)
        p2, _env2 = run_sync(repo, self.tmp, ["--check"])
        self.assertEqual(p2.returncode, 0, dec(p2.stderr))
        self.assertIn("MARKER-MISSING", dec(p2.stdout))


class DigestStabilityTest(env_clean):
    def test_digest_gains_no_paths_or_timestamps(self):
        scan = self.load("scan_digest", SCAN_SCRIPT)
        cfg = {"gate_owner": "aethen22", "approve_comments": {}, "approve_labels": {},
               "revise_prefix": "factory: revise", "stale_working_minutes": 40,
               "working_labels": {"coding": "factory:working-coding"}}
        led = {KEY: {"pid": 4242, "phase": "coding-in-flight", "stage": "coding",
                     "run_started_at": "2026-12-24T12:00:00+00:00"}}

        def fake_run(args, timeout=60):
            if any("/issues" in a for a in args):
                return True, [{"number": 1, "pull_request": None,
                               "labels": [{"name": "factory:working-coding"}],
                               "user": {"login": "aethen22"}}]
            return True, None
        orig = scan.run
        scan.run = fake_run
        scan.log_progress = lambda ev: None      # globals are unbound here; keep the digest check
        scan.gate_comment = lambda *a, **k: ""
        scan.latest_owner_comment = lambda *a, **k: ""
        scan.issue_events_actor_label = lambda *a, **k: False
        try:
            a, _w = scan.scan_issues(cfg, [REPO], led)
            b, _w2 = scan.scan_issues(cfg, [REPO], led)
        finally:
            scan.run = orig
        self.assertEqual("\n".join(sorted(a)), "\n".join(sorted(b)))
        joined = "\n".join(a)
        for path in (self.tmp, MARKER, SYNC_SCRIPT):
            self.assertNotIn(path.replace("\\", "/"), joined.replace("\\", "/"))
        self.assertNotIn("2026-12-24", joined)


class UnreadableCandidateTest(env_clean):
    def test_unreadable_candidate_is_reported_and_discovery_continues(self):
        d = os.path.join(self.tmp, "runtime")
        rt = self.copy_scripts(d, names=("factory-scan.py", "factory_config.py"))
        with open(os.path.join(rt, MARKER), "wb") as fh:
            fh.write(b"\xff\xfe\x00not utf-8\x00")
        # The derived repo root for a script in <tmp>/runtime is <tmp>.
        with open(os.path.join(self.tmp, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(factory_cfg(self.tmp))
        scan = self.load("scan_unreadable", os.path.join(rt, "factory-scan.py"))
        cfg, _paths = scan.resolve_locations()      # marker rejected, derived repo config wins
        self.assertEqual(cfg.get("gate_owner"), "aethen22")
        self.assertEqual(np(scan.CONFIG), np(os.path.join(self.tmp, "config.yaml")))

    def test_only_unreadable_candidates_raise_with_the_reason(self):
        d = os.path.join(self.tmp, "runtime")
        rt = self.copy_scripts(d, names=("factory-scan.py", "factory_config.py"))
        with open(os.path.join(rt, MARKER), "wb") as fh:
            fh.write(b"\xff\xfe\x00not utf-8\x00")
        with open(os.path.join(self.tmp, "config.yaml"), "wb") as fh:
            fh.write(b"\xff\xfe\x00not utf-8\x00")
        scan = self.load("scan_all_unreadable", os.path.join(rt, "factory-scan.py"))
        with self.assertRaises(FileNotFoundError) as ctx:
            scan.resolve_locations()
        msg = str(ctx.exception)
        self.assertEqual(msg.count("unreadable"), 2)
        self.assertIn("factory config not found", msg)


class ReportLocationTest(env_clean):
    """#53 REPORTPATH53 and TOOLSTATE53: reports and the inventory follow the control plane.

    A CI runner inherits the Windows repo_root from config.yaml and never sets FACTORY_REPO,
    so the expanded path names a drive directory that does not exist on the host. Falling back
    to the checkout keeps the artifact beside the analysis; an explicit override stays
    authoritative and a real control-plane root is never replaced."""

    def test_runs_and_state_resolve_inside_the_existing_control_plane(self):
        cfg_mod = self.load("cfg_report_paths", os.path.join(SCRIPTS, "factory_config.py"))
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(repo, "scripts"), exist_ok=True)
        with open(os.path.join(repo, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(factory_cfg(self.tmp))
        script = os.path.join(repo, "scripts", "quality_gate.py")
        self.assertEqual(np(cfg_mod.runs_path(script)), np(repo) + "/runs")
        self.assertEqual(np(cfg_mod.state_path(script)), np(repo) + "/state")

    def test_a_runner_without_the_control_plane_root_falls_back_to_its_checkout(self):
        checkout = os.path.join(self.tmp, "ci")
        scripts = os.path.join(checkout, "scripts")
        os.makedirs(scripts)
        shutil.copy(os.path.join(SCRIPTS, "factory_config.py"), scripts)
        with open(os.path.join(checkout, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(factory_cfg(os.path.join(self.tmp, "not-this-host")))
        script = os.path.join(scripts, "quality_gate.py")
        cfg = self.load("cfg_ci_paths", os.path.join(scripts, "factory_config.py"))
        self.assertEqual(np(cfg.runs_path(script)), np(checkout) + "/runs")
        self.assertEqual(np(cfg.state_path(script)), np(checkout) + "/state")
        os.environ["FACTORY_REPO"] = explicit = os.path.join(self.tmp, "explicit")
        self.assertEqual(np(cfg.runs_path(script)), np(explicit) + "/runs")
        self.assertEqual(np(cfg.state_path(script)), np(explicit) + "/state")
        os.environ["FACTORY_RUNS"] = runs = os.path.join(self.tmp, "runner-temp")
        os.environ["FACTORY_STATE"] = state = os.path.join(self.tmp, "inventory")
        self.assertEqual(np(cfg.runs_path(script)), np(runs))
        self.assertEqual(np(cfg.state_path(script)), np(state))


if __name__ == "__main__":
    unittest.main()
