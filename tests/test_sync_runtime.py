"""Tests for issue #6: sync reads merged default-branch blobs, and stage workers run in
per-item git worktrees (runs/wt-<safe>) that are removed only after the run finished.

No network and no writes to the real Hermes runtime: every case points FACTORY_REPO,
HERMES_HOME, FACTORY_CONFIG and FACTORY_PROGRESS at a throwaway fixture repo.

Run from the repo root: python -m unittest discover -s tests
"""
import ast
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from tests import SESSION_FOOTER
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sync_mod = _load("sync_runtime", os.path.join(ROOT, "scripts", "sync-runtime.py"))
scan = _load("factory_scan", os.path.join(ROOT, "scripts", "factory-scan.py"))

SYNC_SCRIPT = os.path.join(ROOT, "scripts", "sync-runtime.py")
REPO = "aethen22org/software-factory"
KEY = f"{REPO}#1"
from tests.test_worker_lifecycle import SKILLS, offline_skills
CFG = {**SKILLS, "gate_owner": "aethen22", "default_branch": "main", "approve_comments": {},
       "approve_labels": {}, "revise_prefix": "factory: revise", "stale_working_minutes": 40}

# #35 F7: expected job shape, written independently of the files under test, so the fixture's
# fake live store is not derived from the definitions the audit is comparing.
TICK_NAME = "runtime/cron-tick.yaml"
EXPECTED_JOBS = {
    "software-factory-tick": {
        "schedule_kind": "interval", "schedule_minutes": 1, "schedule_display": "every 1m",
        "skills": ["software-factory"], "model": "gyro-gyro-s", "provider": "strata-local",
        "script": "", "monitor_script": "factory-scan.py", "deliver": "inbox", "enabled": True},
    "software-factory-daily-review": {
        "schedule_kind": "cron", "schedule_expr": "0 9 * * *", "schedule_display": "0 9 * * *",
        "skills": ["software-factory"], "model": "gyro-gyro-s", "provider": "strata-local",
        "script": "daily-review-job.py", "monitor_script": "", "deliver": "inbox", "enabled": False},
}


def job_fields(declared, expected):
    """Declared job fields normalized for comparison (#35 F7): the YAML subset keeps scalars
    as strings, so enabled is coerced before it is compared with EXPECTED_JOBS."""
    out = {}
    for key, want in expected.items():
        got = declared.get(key)
        if key == "enabled" and not isinstance(got, bool):
            got = str(got).lower() == "true"
        out[key] = got
    return out


def git(repo, *args):
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True)
    if p.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: "
                             f"{(p.stderr or p.stdout).decode('utf-8', 'replace')}")
    return (p.stdout or b"").decode("utf-8", "replace").strip()


def make_repo(tmp):
    """Throwaway repo: branch main pushed to a bare origin, origin/HEAD wired up."""
    repo = os.path.join(tmp, "repo")
    os.makedirs(os.path.join(repo, "scripts"))
    os.makedirs(os.path.join(repo, "scripts", "sub"))
    os.makedirs(os.path.join(repo, "skills", "software-factory"))
    os.makedirs(os.path.join(repo, "skills", "software-factory", "references"))
    for path, blob in [("scripts/alpha.py", b"merged alpha\n"),
                       ("scripts/beta.py", b"merged beta\n"),
                       ("scripts/sub/deep.py", b"merged deep\n"),
                       ("skills/software-factory/SKILL.md", b"# merged skill\n"),
                       ("skills/software-factory/references/control-plane.md",
                        b"# merged reference\n")]:
        with open(os.path.join(repo, *path.split("/")), "wb") as fh:
            fh.write(blob)
    with open(os.path.join(repo, "config.yaml"), "w", encoding="utf-8") as fh:
        # A factory control-plane config: the acceptance rule (#10) rejects anything without
        # owners/gate_owner, so a fixture config has to declare one.
        fh.write("gate_owner: aethen22\ndefault_branch: main\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "base")
    bare = os.path.join(tmp, "origin.git")
    subprocess.run(["git", "init", "-q", "--bare", bare], capture_output=True)
    git(repo, "remote", "add", "origin", bare)
    git(repo, "push", "-q", "origin", "main:main")
    # A real remote points its own HEAD at the default branch. sync-runtime.py asks ORIGIN for
    # that symref (#35 F1), so the fixture must model the remote's answer, not only the local
    # tracking ref a checkout can rewrite.
    git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
    git(repo, "fetch", "-q", "origin")
    # update-ref resolves the value to a commit and writes a HARD ref, which symbolic-ref
    # then rejects; origin/HEAD must be an actual symref, as a real clone has.
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    return repo


def sync_env(repo, tmp, role="orchestrator"):
    """Fixture environment. Only the orchestrator role may install or ping (#35 F2);
    worker/unprivileged contexts must fail closed."""
    env = dict(os.environ, FACTORY_REPO=repo, HERMES_HOME=os.path.join(tmp, "hermes"),
               FACTORY_CONFIG=os.path.join(repo, "config.yaml"),
               FACTORY_PROGRESS=os.path.join(tmp, "progress.jsonl"))
    if role == "orchestrator":
        env["FACTORY_ORCHESTRATOR"] = "1"
    elif role == "audit":
        env["FACTORY_AUDIT"] = "1"
    return env


def run_sync(repo, tmp, args=(), role="orchestrator"):
    p = subprocess.run([sys.executable, SYNC_SCRIPT, *args], env=sync_env(repo, tmp, role),
                       capture_output=True)
    return p, sync_env(repo, tmp, role)


def merge_fixture(repo):
    """Publish the fixture's declarations and sources to its private bare origin."""
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t",
        "commit", "-q", "-m", "merge surface")
    git(repo, "push", "-q", "origin", "main:main")


def dec(b):
    return (b or b"").decode("utf-8", "replace")


class DriftDetailTest(unittest.TestCase):
    def test_count_edits_and_use_only_the_first_changed_line(self):
        detail = sync_mod._drift_detail
        self.assertEqual(detail(b"keep\nold\nend\n", b"keep\nnew = 1\nend\nextra\n"), (2, 1, "new"))
        self.assertEqual(detail(b"# removed rule\nkeep\n", b"keep\n"), (0, 1, "removed"))
        self.assertEqual(detail(b"empty\n", b""), (0, 1, "empty"))
        self.assertEqual(detail(b"\xff 123\nnext\n", None), (2, 0, "unnamed"))
        self.assertEqual(detail(b"", b"key:private\n"), (1, 0, "key"))
        self.assertEqual(detail(b"", b"name." * 8), (1, 0, ("name." * 8)[:32]))

    def test_values_and_multiline_credential_tails_are_not_identifiers(self):
        for prefix, extra in [(b"", b"'quoted value'"), (b"", b"ghp_" + b"x" * 40),
                              (b'API_KEY="start\n', b'tail-value"'), (b"token: |\n", b"  tail-value"),
                              (b'key = """start\n', b'tail-value"""'), (b"password:\n", b"  tail-value"),
                              (b'"tokens":\n- first\n', b"- tail-value"),
                              (b"payload: >-\n  first\n\n", b"  tail-value: private")]:
            with self.subTest(prefix=prefix):
                self.assertEqual(sync_mod._drift_detail(prefix, prefix + extra), (1, 0, "unnamed"))
                self.assertEqual(sync_mod._drift_detail(prefix + extra, prefix), (0, 1, "unnamed"))

    def test_nested_keys_are_still_identifiers(self):
        prefix = b"agent:\n"
        self.assertEqual(sync_mod._drift_detail(prefix, prefix + b"  model: private\n"), (1, 0, "model:"))

    def test_multiline_values_can_resemble_keys_or_comments(self):
        for name, prefix, extra in [(".env.example", b'profile.id="first\n', b'private=tail"'),
                                    (".env.example", b'profile.id="first\n', b'# private tail"'),
                                    ("runtime/options.yaml", b'options: "first\n', b'  private: tail"')]:
            with self.subTest(name=name, extra=extra):
                self.assertEqual(sync_mod._drift_detail(prefix, prefix + extra, name), (1, 0, "unnamed"))
                self.assertEqual(sync_mod._drift_detail(prefix + extra, prefix, name), (0, 1, "unnamed"))


class SyncFromDefaultBranchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-sync6-")
        self.repo = make_repo(self.tmp)
        self.rt = os.path.join(self.tmp, "hermes", "scripts")
        self.skill = os.path.join(self.tmp, "hermes", "skills", "software-factory")

    def test_refused_off_default_branch_copies_nothing(self):
        git(self.repo, "checkout", "-q", "-b", "factory-software-factory-1")
        with open(os.path.join(self.repo, "scripts", "alpha.py"), "wb") as fh:
            fh.write(b"unmerged stage work\n")
        p, env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 1)
        err = dec(p.stderr)
        self.assertIn("SYNC-FAILED SyncRefusedError", err)
        self.assertIn("HEAD is on factory-software-factory-1", err)
        self.assertIn("origin/main", err)
        self.assertIn("refusing to sync", err)
        self.assertFalse(os.path.exists(os.path.join(env["HERMES_HOME"], "scripts")))
        self.assertFalse(os.path.exists(os.path.join(env["HERMES_HOME"], "skills")))
        self.assertFalse(os.path.exists(env["FACTORY_PROGRESS"]))    # zero progress lines

    def test_dirty_tree_installs_merged_blobs(self):
        with open(os.path.join(self.repo, "scripts", "alpha.py"), "wb") as fh:
            fh.write(b"dirty unmerged\n")
        p, _env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertEqual(open(os.path.join(self.rt, "alpha.py"), "rb").read(), b"merged alpha\n")
        self.assertEqual(open(os.path.join(self.rt, "beta.py"), "rb").read(), b"merged beta\n")
        self.assertEqual(open(os.path.join(self.skill, "SKILL.md"), "rb").read(), b"# merged skill\n")
        # the checkout itself is untouched by the sync
        self.assertEqual(open(os.path.join(self.repo, "scripts", "alpha.py"), "rb").read(),
                         b"dirty unmerged\n")

    def test_check_drift_is_vs_blobs_not_working_tree(self):
        with open(os.path.join(self.repo, "scripts", "alpha.py"), "wb") as fh:
            fh.write(b"dirty unmerged\n")
        p, _env = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p.returncode, 0)
        out = dec(p.stdout)
        self.assertIn("DRIFT scripts/alpha.py scripts/beta.py scripts/sub/deep.py "
                      "skills/software-factory/SKILL.md "
                      "skills/software-factory/references/control-plane.md",
                      out)                     # runtime empty -> everything is drift
        self.assertNotIn("DRIFT none", out)
        run_sync(self.repo, self.tmp)          # sync from blobs
        p2, _env2 = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p2.returncode, 0)
        self.assertEqual(dec(p2.stdout).strip(), "DRIFT none")   # dirty tree reports no drift

    def test_check_reports_extra_line_without_its_value(self):
        p, _ = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        path = Path(self.rt, "alpha.py")
        path.write_bytes(path.read_bytes() + b"runtime.setting = 'private fixture value'\xff\n")
        p, _ = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertEqual(dec(p.stdout).splitlines(), [
            "DRIFT scripts/alpha.py", "DRIFT-DETAIL scripts/alpha.py +1/-0 runtime.setting"])
        self.assertNotIn("private", dec(p.stdout + p.stderr))

    def test_missing_copies_count_blob_lines_and_only_details_are_capped(self):
        p, _ = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        names = [f"scripts/extra-{n:02}.py" for n in range(22)]
        for name in reversed(names):
            Path(self.repo, name).write_bytes(b"first = 1\nsecond = 2\n")
        merge_fixture(self.repo)
        p, _ = run_sync(self.repo, self.tmp, ["--dry-run"])
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertEqual(dec(p.stdout).splitlines(), [
            "DRIFT " + " ".join(names),
            *(f"DRIFT-DETAIL {name} +2/-0 first" for name in names[:20]),
            "DRIFT-DETAIL TRUNCATED hidden=2"])
        self.assertFalse(Path(self.rt, "extra-00.py").exists())

    def test_protected_destination_has_no_drift_detail(self):
        Path(self.rt, "alpha.py").mkdir(parents=True)
        with mock.patch.dict(os.environ, sync_env(self.repo, self.tmp)):
            result = sync_mod.sync(check_only=True)
        self.assertTrue(result["protected"])
        self.assertNotIn("scripts/alpha.py", result["drift_details"])
        self.assertEqual(result["drift_details"]["scripts/beta.py"], (1, 0, "merged"))

    def test_check_on_non_default_head_reports_and_does_not_exit_1(self):
        git(self.repo, "checkout", "-q", "-b", "factory-software-factory-1")
        p, _env = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p.returncode, 0)
        out = dec(p.stdout)
        self.assertIn("HEAD factory-software-factory-1 != origin/main", out)
        self.assertIn("DRIFT", out)

    def test_missing_in_default_is_drift_not_a_skip(self):
        # Tracked (staged) but never merged -> real drift, sync refuses.
        with open(os.path.join(self.repo, "scripts", "unmerged.py"), "wb") as fh:
            fh.write(b"never merged\n")
        git(self.repo, "add", "scripts/unmerged.py")
        p, _env = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p.returncode, 0)
        self.assertIn("MISSING-IN-DEFAULT scripts/unmerged.py", dec(p.stdout))
        self.assertNotIn("DRIFT-DETAIL scripts/unmerged.py", dec(p.stdout))
        p2, env2 = run_sync(self.repo, self.tmp)
        self.assertEqual(p2.returncode, 1)
        self.assertIn("MISSING-IN-DEFAULT scripts/unmerged.py", dec(p2.stderr))
        self.assertFalse(os.path.exists(os.path.join(env2["HERMES_HOME"], "scripts")))

    def test_skill_guidance_installs_from_default_and_branch_only_guidance_refuses(self):
        """#27 adversary F1: the runtime skill copy comes from the merged blob, so guidance
        tracked on a stage branch but never merged is reported and refuses - it can never be
        installed, which is the guarantee a default-branch pin is meant to provide."""
        merged_rel = "skills/software-factory/references/merged-rule.md"
        with open(os.path.join(self.repo, *merged_rel.split("/")), "wb") as fh:
            fh.write(b"merged guidance blob\n")
        git(self.repo, "add", merged_rel)
        git(self.repo, "-c", "user.email=t@example.com", "-c", "user.name=t",
            "commit", "-q", "-m", "merged guidance")
        git(self.repo, "push", "-q", "origin", "main:main")

        branch_rel = "skills/software-factory/references/branch-only.md"
        with open(os.path.join(self.repo, *branch_rel.split("/")), "wb") as fh:
            fh.write(b"tracked on a branch, never merged\n")
        git(self.repo, "add", branch_rel)

        p, _env = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertIn(f"MISSING-IN-DEFAULT {branch_rel}", dec(p.stdout))

        p2, env2 = run_sync(self.repo, self.tmp)
        self.assertEqual(p2.returncode, 1, dec(p2.stderr))
        self.assertIn(f"MISSING-IN-DEFAULT {branch_rel}", dec(p2.stderr))
        self.assertFalse(os.path.exists(os.path.join(env2["HERMES_HOME"], "skills")))

        git(self.repo, "rm", "-q", "--cached", branch_rel)
        os.remove(os.path.join(self.repo, *branch_rel.split("/")))
        p3, _env3 = run_sync(self.repo, self.tmp)
        self.assertEqual(p3.returncode, 0, dec(p3.stderr))
        # what lands in the runtime is the default-branch blob, byte for byte
        self.assertEqual(open(os.path.join(self.skill, "references", "merged-rule.md"),
                              "rb").read(), b"merged guidance blob\n")

    def test_untracked_checkout_artifact_does_not_block_sync(self):
        """F1: __pycache__ and scratch files in the checkout are local artifacts. The sync
        reads blobs, so they can never be installed and must not fail the sync forever."""
        pyc = os.path.join(self.repo, "scripts", "__pycache__")
        os.makedirs(pyc, exist_ok=True)
        with open(os.path.join(pyc, "alpha.pyc"), "wb") as fh:
            fh.write(b"\x00cached\x00")
        with open(os.path.join(self.repo, "scripts", "scratch_probe.py"), "wb") as fh:
            fh.write(b"probe\n")
        p, _env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        p2, _env2 = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p2.returncode, 0, dec(p2.stderr))
        self.assertEqual(dec(p2.stdout).strip(), "DRIFT none")

    def test_stray_runtime_is_drift(self):
        os.makedirs(self.rt, exist_ok=True)
        with open(os.path.join(self.rt, "ghost.py"), "wb") as fh:
            fh.write(b"runtime ahead of main\n")
        p, _env = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p.returncode, 0)
        self.assertIn("STRAY-RUNTIME scripts/ghost.py", dec(p.stdout))

    def test_user_owned_runtime_files_are_reported_not_blocking(self):
        """F1/#27 §2: the runtime's own config, byte-code caches and other skills' subdirectories
        are USER-CONFIG — reported for ownership, never written, never a sync blocker."""
        os.makedirs(os.path.join(self.rt, "__pycache__"), exist_ok=True)
        os.makedirs(os.path.join(self.rt, "whatsapp-bridge"), exist_ok=True)
        for path, blob in [("factory-config.yaml", b"default_branch: main\n"),
                           ("__pycache__/alpha.pyc", b"\x00cached\x00"),
                           ("whatsapp-bridge/bridge.py", b"not factory\n")]:
            with open(os.path.join(self.rt, *path.split("/")), "wb") as fh:
                fh.write(blob)
        p, env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertEqual(open(os.path.join(self.rt, "alpha.py"), "rb").read(), b"merged alpha\n")
        self.assertTrue(os.path.isfile(os.path.join(self.rt, "factory-config.yaml")))
        p2, _env2 = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p2.returncode, 0)
        out = dec(p2.stdout)
        self.assertIn("DRIFT none", out)
        self.assertIn("USER-CONFIG scripts/whatsapp-bridge/bridge.py", out)
        self.assertNotIn("USER-CONFIG scripts/factory-config.yaml", out)   # generated, own key
        self.assertNotIn("IGNORED-RUNTIME", out)                           # bucket renamed (#27 §2)
        self.assertNotIn("STRAY-RUNTIME", out)
        # the owner's file is left byte-identical: a sync never rewrites user content
        self.assertEqual(open(os.path.join(self.rt, "whatsapp-bridge", "bridge.py"), "rb").read(),
                         b"not factory\n")

    def test_progress_line_carries_kind_sync_and_source_sha(self):
        sha = git(self.repo, "rev-parse", "origin/main")
        with open(os.path.join(self.repo, "scripts", "alpha.py"), "wb") as fh:
            fh.write(b"dirty\n")
        p, env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        rows = [json.loads(l) for l in open(env["FACTORY_PROGRESS"], encoding="utf-8") if l.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "sync")
        self.assertTrue(rows[0]["note"].startswith("copied "))
        self.assertEqual(rows[0]["note"], f"copied scripts/alpha.py scripts/beta.py "
                                          f"scripts/sub/deep.py "
                                          f"skills/software-factory/SKILL.md "
                                          f"skills/software-factory/references/control-plane.md "
                                          f"from {sha}; marker copied")
        run_sync(self.repo, self.tmp)          # nothing to copy now
        rows2 = [json.loads(l) for l in open(env["FACTORY_PROGRESS"], encoding="utf-8") if l.strip()]
        self.assertEqual(rows2[1]["note"], f"unchanged from {sha}")   # marker unchanged: no churn
        self.assertEqual(rows2[1]["kind"], "sync")


    def test_origin_head_absent_resolves_config_then_never_raises(self):
        """F4: sync-runtime and factory-scan must agree on precedence. With origin/HEAD
        deleted the config key wins; with neither, literal main - and sync never raises."""
        git(self.repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        p, _env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))     # config.yaml default_branch: main
        self.assertEqual(sync_mod.resolve_default_branch(self.repo, ""), "main")
        self.assertEqual(sync_mod.resolve_default_branch(self.repo, "main"), "main")
        self.assertEqual(scan.default_ref({"default_branch": "main"}, self.repo), "main")

    def test_local_only_default_is_refused(self):
        """F4/#35 F1: a default_branch that exists only as a local branch was never merged, and
        origin's own HEAD says otherwise, so installing from it would ship unmerged code."""
        git(self.repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        git(self.repo, "checkout", "-q", "-b", "local-only")
        with open(os.path.join(self.repo, "scripts", "alpha.py"), "wb") as fh:
            fh.write(b"unmerged local branch\n")
        git(self.repo, "-c", "user.email=t@example.com", "-c", "user.name=t",
            "commit", "-q", "-am", "local")
        with open(os.path.join(self.repo, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write("gate_owner: aethen22\ndefault_branch: local-only\n")
        p, env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 1)
        err = dec(p.stderr)
        self.assertIn("HEAD is on local-only, not origin/main", err)
        self.assertIn("refusing to sync", err)
        self.assertFalse(os.path.exists(os.path.join(env["HERMES_HOME"], "scripts")))
        p2, _env2 = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p2.returncode, 0, dec(p2.stderr))
        self.assertIn("DEFAULT-CONFLICT config default_branch local-only != origin main",
                      dec(p2.stdout))
        self.assertIn("HEAD local-only != origin/main", dec(p2.stdout))

    def test_pushed_topic_branch_naming_itself_installs_nothing(self):
        """#35 F1: the canonical branch is origin's HEAD, so a topic branch cannot nominate
        itself. The branch is pushed (a tracking ref exists), the working config declares it as
        default_branch, and HEAD sits on the real default - both old checks passed; now nothing
        installs and --check names the disagreement."""
        topic = "factory-software-factory-9"
        git(self.repo, "checkout", "-q", "-b", topic)
        with open(os.path.join(self.repo, "scripts", "alpha.py"), "wb") as fh:
            fh.write(b"topic bytes, never merged\n")
        git(self.repo, "-c", "user.email=t@example.com", "-c", "user.name=t",
            "commit", "-q", "-am", "topic")
        git(self.repo, "push", "-q", "origin", f"{topic}:{topic}")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        with open(os.path.join(self.repo, "config.yaml"), "w", encoding="utf-8") as fh:
            fh.write(f"gate_owner: aethen22\ndefault_branch: {topic}\n")
        self.assertEqual(git(self.repo, "rev-parse", "refs/remotes/origin/" + topic),
                         git(self.repo, "rev-parse", topic))     # the self-nomination is real
        p, env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 1, dec(p.stdout))
        err = dec(p.stderr)
        self.assertIn("default branch unverifiable", err)
        self.assertIn(f"config declares {topic}", err)
        self.assertIn("refusing to sync", err)
        self.assertFalse(os.path.exists(os.path.join(env["HERMES_HOME"], "scripts")))
        self.assertFalse(os.path.exists(os.path.join(env["HERMES_HOME"], "skills")))
        self.assertFalse(os.path.exists(env["FACTORY_PROGRESS"]))    # zero files, zero rows
        p2, _env2 = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p2.returncode, 0, dec(p2.stderr))
        self.assertIn(f"DEFAULT-CONFLICT config default_branch {topic} != origin main",
                      dec(p2.stdout))


class FakeProc:
    pid = 4242


class _StubSubprocess:
    """Namespace whose Popen is captured while run() stays the real one. Patching the stdlib
    subprocess.Popen attribute (as scan.subprocess.Popen = ...) would also break the scan's
    own git worktree calls and the fixture's git commands."""

    def __init__(self, real, calls):
        self.real, self.calls = real, calls

    def run(self, *a, **k):
        return self.real.run(*a, **k)
    # Constants the scan passes to Popen (stdout=..., stderr=..., stdin=...).
    STDOUT = subprocess.STDOUT
    DEVNULL = subprocess.DEVNULL

    def Popen(self, *a, **k):
        self.calls.append((a, k))
        return FakeProc()


class WorkerWorktreeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-wt6-")
        offline_skills(self, scan, self.tmp)
        self.repo = make_repo(self.tmp)
        self.orig = {"REPO_ROOT": scan.REPO_ROOT, "STATE": scan.STATE, "RUNS": scan.RUNS,
                     "PROGRESS": scan.PROGRESS, "subprocess": scan.subprocess,
                     "run": scan.run, "log_progress": scan.log_progress,
                     "gate_comment": scan.gate_comment,
                     "issue_events_actor_label": scan.issue_events_actor_label,
                     "latest_owner_comment": scan.latest_owner_comment,
                     "resolve_locations": scan.resolve_locations,
                     "repo_list": scan.repo_list, "load_ledger": scan.load_ledger,
                     "save_ledger": scan.save_ledger}
        scan.REPO_ROOT = self.repo
        scan.STATE = os.path.join(self.tmp, "state")
        scan.RUNS = os.path.join(self.tmp, "runs")
        scan.PROGRESS = os.path.join(self.tmp, "progress.jsonl")
        self.logs, self.popen_calls = [], []
        scan.subprocess = _StubSubprocess(subprocess, self.popen_calls)
        scan.log_progress = lambda ev: self.logs.append(ev)
        scan.gate_comment = lambda *a, **k: None
        scan.issue_events_actor_label = lambda *a, **k: False
        scan.latest_owner_comment = lambda *a, **k: ""
        scan.run = lambda args, timeout=60: (True, [])

    def tearDown(self):
        for name, value in self.orig.items():
            if name == "subprocess":
                scan.subprocess = value
            else:
                setattr(scan, name, value)

    def _spawn(self, led):
        return scan.spawn_stage_worker(CFG, {"key": KEY, "repo": REPO, "number": 1,
                                             "action": "orphan-coding->respawn",
                                             "signal": None}, led)

    def test_spawn_runs_in_per_item_worktree(self):
        led = {}
        ok, msg = self._spawn(led)
        self.assertTrue(ok, msg)
        self.assertEqual(msg, "spawned coding attempt 1 pid 4242")
        wt = scan.posix_path(os.path.join(scan.RUNS, "wt-aethen22org-software-factory-1"))
        self.assertEqual(self.popen_calls[0][1]["cwd"], wt)
        self.assertEqual(led[KEY]["worktree"], wt)
        self.assertTrue(os.path.isdir(os.path.join(wt, "scripts")))      # real checkout
        self.assertTrue(os.path.isfile(os.path.join(wt, "scripts", "alpha.py")))
        body = open(os.path.join(scan.STATE, "aethen22org-software-factory-1-coding-1.prompt"),
                    encoding="utf-8").read()
        self.assertIn(f"Work only inside {wt.replace(chr(92), '/')}", body)   # F3 forward slashes
        self.assertNotIn("\\", body)
        self.assertNotIn(f"Work only inside {self.repo}", body)
        self.assertEqual(self.popen_calls[0][1]["cwd"], wt)                   # cwd stays native

    def test_control_plane_checkout_stays_clean(self):
        ok, _msg = self._spawn({})
        self.assertTrue(ok)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertFalse(os.path.exists(os.path.join(self.repo, "runs")))

    def test_worktree_reused_for_a_stale_orphan_lock(self):
        wt = os.path.join(scan.RUNS, "wt-aethen22org-software-factory-1")
        self.assertTrue(scan.ensure_worker_worktree(CFG, wt)[0])
        with open(os.path.join(wt, "keep-me.txt"), "w", encoding="utf-8") as fh:
            fh.write("uncommitted worker edit\n")
        ok, msg = self._spawn({})
        self.assertTrue(ok, msg)
        self.assertEqual(open(os.path.join(wt, "keep-me.txt"), encoding="utf-8").read(),
                         "uncommitted worker edit\n")

    def test_stale_non_worktree_directory_is_preserved_not_replaced(self):
        """F3 (#45 review-2): an unregistered directory may still hold local-only work (the
        spec comment draft, uncommitted edits). Refusing to rebuild it is the safe answer;
        the spawn then refuses rather than running in the control-plane checkout."""
        wt = os.path.join(scan.RUNS, "wt-aethen22org-software-factory-1")
        os.makedirs(wt, exist_ok=True)
        with open(os.path.join(wt, "junk.txt"), "w", encoding="utf-8") as fh:
            fh.write("not a worktree\n")
        ok, msg = scan.ensure_worker_worktree(CFG, wt)
        self.assertFalse(ok)
        self.assertIn("preserved", msg)
        self.assertTrue(os.path.isfile(os.path.join(wt, "junk.txt")))
        self.assertFalse(os.path.exists(os.path.join(wt, "scripts", "alpha.py")))
        led = {}
        ok, msg = self._spawn(led)
        self.assertFalse(ok)
        self.assertIn("worktree unavailable", msg)
        self.assertEqual(self.popen_calls, [])

    def test_the_scan_has_no_worktree_disposal_path(self):
        """F3: disposal lives in the daily terminal-state cleanup, not in the tick. Neither a
        footer nor an abort may force-remove a checkout, and the scan exposes no removal API."""
        wt = os.path.join(scan.RUNS, "wt-aethen22org-software-factory-1")
        ok, _msg = scan.ensure_worker_worktree(CFG, wt)
        self.assertTrue(ok)
        self.assertTrue(os.path.isdir(wt))
        self.assertFalse(hasattr(scan, "remove_worker_worktree"))
        self.assertNotIn("import shutil", Path(ROOT, "scripts", "factory-scan.py").read_text(encoding="utf-8"))
        no_footer = os.path.join(self.tmp, "runs", "coding-1.out")
        with open(no_footer, "w", encoding="utf-8") as fh:
            fh.write("killed mid tool call\n")
        footer = os.path.join(self.tmp, "runs", "coding-2.out")
        with open(footer, "w", encoding="utf-8") as fh:
            fh.write("done\n\n" + SESSION_FOOTER)
        for run_out in (no_footer, footer):
            scan.load_ledger = lambda entry={"run_out": run_out, "worktree": wt}: {KEY: entry}
            scan.resolve_locations = lambda: (CFG, [])
            scan.repo_list = lambda cfg: ([REPO], [])
            scan.scan_issues = lambda cfg, repos, state: (
                [f"{KEY} coding-in-flight collect-coding"],
                [{"key": KEY, "repo": REPO, "number": 1, "phase": "coding-in-flight",
                  "action": "collect-coding", "approved": {}, "signal": None}])
            scan.scan_projects = lambda cfg, state: ([], [])
            scan.save_ledger = lambda value: None
            scan.main()
            self.assertTrue(os.path.isdir(wt), f"{run_out} disposed the checkout")

    def test_collect_tick_reports_no_disposal_and_keeps_going(self):
        """F3: the tick cannot delete anything, so it also cannot fail deleting anything."""
        wt = os.path.join(self.tmp, "not-a-worktree")
        os.makedirs(wt, exist_ok=True)
        footer = os.path.join(self.tmp, "finished.out")
        with open(footer, "w", encoding="utf-8") as fh:
            fh.write("done\n\n" + SESSION_FOOTER)
        scan.REPO_ROOT = self.tmp          # not a git repo: any removal would have failed
        scan.resolve_locations = lambda: (CFG, [])
        scan.repo_list = lambda cfg: ([REPO], [])
        scan.load_ledger = lambda: {KEY: {"worktree": wt, "phase": "coding-in-flight",
                                          "run_out": footer}}
        saved = {}
        scan.save_ledger = lambda value: saved.update(value)
        scan.scan_issues = lambda cfg, repos, state: (
            [f"{KEY} coding-in-flight collect-coding"],
            [{"key": KEY, "repo": REPO, "number": 1, "phase": "coding-in-flight",
              "action": "collect-coding", "approved": {}, "signal": None}])
        scan.scan_projects = lambda cfg, state: ([], [])
        scan.main()                                          # must not raise
        self.assertEqual([l for l in self.logs if l.get("kind") == "worktree"], [])
        self.assertTrue(os.path.isdir(wt))                 # kept for daily cleanup

    def test_spawn_refuses_without_a_worktree(self):
        """F2: a worktree failure must never fall back to the control-plane checkout."""
        scan.REPO_ROOT = self.tmp          # not a git repo -> git worktree add fails
        led = {}
        ok, msg = self._spawn(led)
        self.assertFalse(ok)
        self.assertIn("worktree unavailable", msg)
        self.assertEqual(self.popen_calls, [])
        self.assertNotIn("worktree", led.get(KEY, {}))
        self.assertFalse(os.path.exists(os.path.join(scan.STATE,
                                                     "aethen22org-software-factory-1-coding-1.prompt")))
        fails = [l for l in self.logs if l.get("kind") == "worktree"]
        self.assertEqual(len(fails), 1)
        self.assertEqual(fails[0]["status"], "fail")

    def test_digest_bytes_stable_with_worktree_and_pid(self):
        led = {KEY: {"pid": 4242, "phase": "coding-in-flight", "stage": "coding",
                     "worktree": os.path.join(scan.RUNS, "wt-aethen22org-software-factory-1"),
                     "run_started_at": "2026-12-23T12:00:00+00:00"}}

        def fake_run(args, timeout=60):
            if any("/issues" in a for a in args):
                return True, [{"number": 1, "pull_request": None,
                               "labels": [{"name": "factory:working-coding"}],
                               "user": {"login": "aethen22"}}]
            return True, None
        scan.run = fake_run
        a, _w = scan.scan_issues(CFG, [REPO], led)
        b, _w2 = scan.scan_issues(CFG, [REPO], led)
        joined = "\n".join(a)
        self.assertEqual("\n".join(sorted(a)), "\n".join(sorted(b)))
        self.assertNotIn("wt-", joined)
        self.assertNotIn("4242", joined)
        self.assertNotIn(self.repo.replace("/", "-"), joined.replace(KEY, ""))

    def test_abort_also_keeps_the_checkout_and_its_local_spec(self):
        """F3: an owner abort is a reason to preserve evidence, not to destroy it."""
        wt = os.path.join(scan.RUNS, "wt-aethen22org-software-factory-1")
        self.assertTrue(scan.ensure_worker_worktree(CFG, wt)[0])
        spec = os.path.join(wt, "docs", "specs", "issue-1.md")
        os.makedirs(os.path.dirname(spec), exist_ok=True)
        with open(spec, "w", encoding="utf-8") as fh:
            fh.write("local-only spec\n")
        scan.resolve_locations = lambda: (CFG, [])
        scan.repo_list = lambda cfg: ([REPO], [])
        scan.load_ledger = lambda: {KEY: {"worktree": wt, "phase": "blocked",
                                          "run_out": os.path.join(self.tmp, "none.out")}}
        scan.save_ledger = lambda value: None
        scan.scan_issues = lambda cfg, repos, state: (
            [f"{KEY} blocked abort"],
            [{"key": KEY, "repo": REPO, "number": 1, "phase": "blocked",
              "action": "abort", "approved": {}, "signal": None}])
        scan.scan_projects = lambda cfg, state: ([], [])
        scan.main()
        self.assertTrue(os.path.isdir(wt))
        self.assertTrue(os.path.isfile(spec))


class UntrackMigrationTest(unittest.TestCase):
    """#45 review-2 F21: untracking logs/ and docs/specs/ must neither lose the live job log
    nor block the update in a checkout that still tracks them - including a SECOND checkout,
    which is where the post-merge control-plane refresh lands."""

    LOG = json.dumps({"ts": "2026-12-26T00:00:00+00:00", "kind": "tick"}) + "\n"
    SPEC = "# Spec\nfull text\n"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-untrack45-")
        self.repo = make_repo(self.tmp)
        os.makedirs(os.path.join(self.repo, "logs"))
        os.makedirs(os.path.join(self.repo, "docs", "specs"))
        Path(self.repo, "logs", "progress.jsonl").write_text(self.LOG, encoding="utf-8")
        Path(self.repo, "docs", "specs", "issue-9.md").write_text(self.SPEC, encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.email=t@example.com", "-c", "user.name=t",
            "commit", "-q", "-m", "legacy tracked logs and specs")
        git(self.repo, "push", "-q", "origin", "main:main")
        self.base = git(self.repo, "rev-parse", "HEAD")
        # The #45 head untracks them; the files stay on disk in the originating checkout.
        git(self.repo, "rm", "--cached", "-q", "logs/progress.jsonl", "docs/specs/issue-9.md")
        Path(self.repo, ".gitignore").write_text("logs/\ndocs/specs/\nstate/\nruns/\n",
                                                 encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.email=t@example.com", "-c", "user.name=t",
            "commit", "-q", "-m", "untrack logs and specs")
        git(self.repo, "push", "-q", "origin", "main:main")
        self.head = git(self.repo, "rev-parse", "HEAD")

    def second_checkout(self, appended=False):
        other = os.path.join(self.tmp, "checkout2")
        subprocess.run(["git", "clone", "-q", os.path.join(self.tmp, "origin.git"), "checkout2"],
                       cwd=self.tmp, capture_output=True)
        git(other, "checkout", "-q", self.base)
        if appended:
            Path(other, "logs", "progress.jsonl").write_text(
                self.LOG + json.dumps({"ts": "2026-12-26T01:00:00+00:00", "kind": "stage"}) + "\n",
                encoding="utf-8")
        return other

    def run_step(self, checkout, flag):
        p = subprocess.run([sys.executable, SYNC_SCRIPT, flag, "--writers-stopped"],
                           env=sync_env(checkout, self.tmp), capture_output=True)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        return dec(p.stdout)

    def test_update_without_migration_loses_a_clean_tracked_log(self):
        """The defect, proven on a second checkout: git deletes a clean tracked file the new
        commit does not carry."""
        other = self.second_checkout()
        git(other, "checkout", "-q", self.head)
        self.assertFalse(Path(other, "logs", "progress.jsonl").exists())
        self.assertFalse(Path(other, "docs", "specs", "issue-9.md").exists())

    def test_update_without_migration_refuses_an_appended_log(self):
        other = self.second_checkout(appended=True)
        blob = Path(other, "logs", "progress.jsonl").read_text(encoding="utf-8")
        p = subprocess.run(["git", "-C", other, "checkout", "-q", self.head], capture_output=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("progress.jsonl", dec(p.stderr) + dec(p.stdout))
        self.assertEqual(Path(other, "logs", "progress.jsonl").read_text(encoding="utf-8"), blob)

    def test_preserve_then_update_then_restore_round_trips_both_files(self):
        other = self.second_checkout()
        out = self.run_step(other, "--preserve-untracked")
        self.assertIn("untrack-migration saved logs/progress.jsonl", out)
        self.assertIn("untrack-migration saved docs/specs/issue-9.md", out)
        self.assertIn("preserved=2", out)
        git(other, "checkout", "-q", self.head)
        self.assertFalse(Path(other, "logs", "progress.jsonl").exists())
        out = self.run_step(other, "--restore-untracked")
        self.assertIn("restored=2", out)
        self.assertEqual(Path(other, "logs", "progress.jsonl").read_text(encoding="utf-8"), self.LOG)
        self.assertEqual(Path(other, "docs", "specs", "issue-9.md").read_text(encoding="utf-8"),
                         self.SPEC)
        self.assertEqual(git(other, "status", "--porcelain"), "")   # restored, ignored, clean
        # The snapshot is consumed, so a repeat restore changes nothing.
        self.assertIn("restored=0", self.run_step(other, "--restore-untracked"))

    def test_appended_log_survives_the_migration_with_its_new_lines(self):
        other = self.second_checkout(appended=True)
        blob = Path(other, "logs", "progress.jsonl").read_text(encoding="utf-8")
        self.assertIn("saved logs/progress.jsonl", self.run_step(other, "--preserve-untracked"))
        git(other, "checkout", "-q", self.head)
        self.run_step(other, "--restore-untracked")
        self.assertEqual(Path(other, "logs", "progress.jsonl").read_text(encoding="utf-8"), blob)

    def test_restore_never_overwrites_bytes_a_newer_writer_produced(self):
        other = self.second_checkout()
        self.run_step(other, "--preserve-untracked")
        git(other, "checkout", "-q", self.head)
        os.makedirs(os.path.join(other, "logs"), exist_ok=True)
        Path(other, "logs", "progress.jsonl").write_text("written after the update\n",
                                                         encoding="utf-8")
        out = self.run_step(other, "--restore-untracked")
        self.assertIn("kept-newer logs/progress.jsonl", out)
        self.assertEqual(Path(other, "logs", "progress.jsonl").read_text(encoding="utf-8"),
                         "written after the update\n")

    def test_forward_slash_root_and_only_manifest_members_are_restored(self):
        other = Path(self.second_checkout()).as_posix()
        self.run_step(other, "--preserve-untracked")
        home = Path(other, "state", "untrack-migration")
        for rel in ("operator-note.txt", "logs/other.jsonl"):
            (home / rel).write_bytes(b"not a saved file")
        git(other, "checkout", "-q", self.head)
        self.assertIn("restored=2", self.run_step(other, "--restore-untracked"))
        for rel in ("operator-note.txt", "logs/other.jsonl"):
            self.assertEqual((home / rel).read_bytes(), b"not a saved file")
            self.assertFalse(Path(other, rel).exists())

    def test_required_writer_stop_and_late_legacy_append(self):
        other = self.second_checkout()
        log = Path(other, "logs/progress.jsonl")
        p = subprocess.run([sys.executable, SYNC_SCRIPT, "--preserve-untracked"],
                           env=sync_env(other, self.tmp), capture_output=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("writers-stopped", dec(p.stderr))
        rename = Path.rename

        def append_before_move(path, destination):
            if path == log:
                # Legacy writer ignores progress.lock; it writes after inventory.
                with log.open("ab") as fh:
                    fh.write(b"last legacy row\n")
            return rename(path, destination)

        before = log.read_bytes()
        with mock.patch.object(Path, "rename", append_before_move):
            sync_mod.preserve_untracked(other, "main")
        git(other, "checkout", "-q", self.head)
        self.run_step(other, "--restore-untracked")
        self.assertEqual(log.read_bytes(), before + b"last legacy row\n")

    def test_interrupted_preserve_retries_without_replacing_saved_history(self):
        other = self.second_checkout(appended=True)
        log = Path(other, "logs/progress.jsonl")
        before = log.read_bytes()
        save = sync_mod.factory_config.save_json

        def interrupted(path, data):
            if not log.exists():
                raise OSError("interrupted before checkpoint")
            save(path, data)

        with mock.patch.object(sync_mod.factory_config, "save_json", interrupted), self.assertRaises(OSError):
            sync_mod.preserve_untracked(other, "main")
        self.run_step(other, "--preserve-untracked")
        sync_mod.factory_config.append_progress(log, "new writer\n")
        with self.assertRaisesRegex(sync_mod.SyncRefusedError, "writer recreated"):
            sync_mod.preserve_untracked(other, "main")
        self.assertEqual(Path(other, "state/untrack-migration/logs/progress.jsonl").read_bytes(), before)
        self.assertEqual(log.read_text(encoding="utf-8"), "new writer\n")

    def test_tampering_or_redirection_on_backup_side_refuses_restore(self):
        other = self.second_checkout()
        self.run_step(other, "--preserve-untracked")
        git(other, "checkout", "-q", self.head)
        saved = Path(other, "state/untrack-migration/docs/specs/issue-9.md")
        link = Path(other, "operator-copy")
        os.link(saved, link)
        with self.assertRaisesRegex(sync_mod.SyncRefusedError, "redirected"):
            sync_mod.restore_untracked(other, "main")
        link.unlink()
        saved.write_bytes(b"substituted")
        with self.assertRaisesRegex(sync_mod.SyncRefusedError, "checksum"):
            sync_mod.restore_untracked(other, "main")
        self.assertFalse(Path(other, "docs/specs/issue-9.md").exists())
        self.assertTrue(saved.exists())

    def test_a_stage_worker_cannot_run_the_migration(self):
        """Orchestrator-only, like --ping: a worker never rearranges a checkout it may not update."""
        other = self.second_checkout()
        for flag in ("--preserve-untracked", "--restore-untracked"):
            p = subprocess.run([sys.executable, SYNC_SCRIPT, flag],
                               env=sync_env(other, self.tmp, role="worker"), capture_output=True)
            self.assertNotEqual(p.returncode, 0, f"{flag} ran as a worker")
            self.assertIn("orchestrator", dec(p.stderr))
            self.assertEqual(Path(other, "logs", "progress.jsonl").read_text(encoding="utf-8"),
                             self.LOG)


class NestedRuntimeWalkTest(unittest.TestCase):
    """#9: nested blobs install at depth, and the runtime walk prunes junk directories so a
    cached .py or a hand-placed .git inside the runtime can never refuse sync forever."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-sync9-")
        self.repo = make_repo(self.tmp)
        self.rt = os.path.join(self.tmp, "hermes", "scripts")
        self.skill = os.path.join(self.tmp, "hermes", "skills", "software-factory")

    def test_nested_blob_is_drift_before_any_copy(self):
        p, _env = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        out = dec(p.stdout)
        self.assertIn("DRIFT", out)
        self.assertIn("skills/software-factory/references/control-plane.md", out)
        self.assertIn("scripts/sub/deep.py", out)
        self.assertFalse(os.path.isfile(os.path.join(self.skill, "references",
                                                     "control-plane.md")))  # check writes nothing
        self.assertFalse(os.path.isfile(os.path.join(self.rt, "sub", "deep.py")))

    def test_nested_copy_mirrors_path_and_bytes(self):
        p, _env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        for dst, blob_path in [(os.path.join(self.rt, "sub", "deep.py"), "scripts/sub/deep.py"),
                               (os.path.join(self.skill, "references", "control-plane.md"),
                                "skills/software-factory/references/control-plane.md")]:
            self.assertTrue(os.path.isfile(dst), blob_path)
            ok, blob = sync_mod._git(self.repo, ["show", f"origin/main:{blob_path}"])
            self.assertTrue(ok, blob)
            self.assertEqual(open(dst, "rb").read(), blob)
        p2, _env2 = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p2.returncode, 0, dec(p2.stderr))
        self.assertEqual(dec(p2.stdout).strip(), "DRIFT none")

    def test_junk_dirs_in_runtime_are_neither_copied_nor_reported(self):
        pyc = os.path.join(self.rt, "__pycache__")
        os.makedirs(pyc)
        with open(os.path.join(pyc, "alpha.pyc"), "wb") as fh:
            fh.write(b"\x00cached\x00")
        with open(os.path.join(pyc, "ghost.py"), "wb") as fh:
            fh.write(b"byte-code cache, never installed content\n")
        dotgit = os.path.join(self.rt, ".git")
        os.makedirs(dotgit)
        with open(os.path.join(dotgit, "HEAD"), "w", encoding="utf-8") as fh:
            fh.write("ref: refs/heads/main\n")
        p, _env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))     # ghost.py must not block sync
        p2, _env2 = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p2.returncode, 0, dec(p2.stderr))
        out = dec(p2.stdout)
        self.assertNotIn("__pycache__", out)
        self.assertNotIn(".git", out)
        self.assertNotIn("STRAY-RUNTIME", out)
        self.assertEqual(out.strip(), "DRIFT none")
        self.assertEqual(open(os.path.join(self.rt, "alpha.py"), "rb").read(), b"merged alpha\n")

    def test_non_files_are_skipped_not_read(self):
        os.makedirs(self.rt, exist_ok=True)
        try:
            os.symlink(os.path.join(self.rt, "definitely-missing-target"),
                       os.path.join(self.rt, "broken-link.py"))
        except OSError as e:
            self.skipTest(f"symlinks unavailable on this host: {type(e).__name__}: {e}")
        p, _env = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertNotIn("broken-link.py", dec(p.stdout))

    def test_progress_note_lists_repo_relative_names(self):
        sha = git(self.repo, "rev-parse", "origin/main")
        p, env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        rows = [json.loads(l) for l in open(env["FACTORY_PROGRESS"], encoding="utf-8") if l.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "sync")
        self.assertIn("scripts/sub/deep.py", rows[0]["note"])
        self.assertIn("skills/software-factory/references/control-plane.md", rows[0]["note"])
        self.assertIn(sha, rows[0]["note"])
        run_sync(self.repo, self.tmp)              # nothing to copy now
        rows2 = [json.loads(l) for l in open(env["FACTORY_PROGRESS"], encoding="utf-8") if l.strip()]
        self.assertEqual(rows2[-1]["note"], f"unchanged from {sha}")
        # sync_env keeps the real logs/progress.jsonl untouched
        real = os.path.join(ROOT, "logs", "progress.jsonl")
        if os.path.isfile(real):
            self.assertNotIn(sha, open(real, encoding="utf-8").read())


class SyncSurfaceTest(unittest.TestCase):
    """#27 §1: which directories install is declared in config.yaml, not hardcoded."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-surface27-")
        self.repo = make_repo(self.tmp)
        self.rt = os.path.join(self.tmp, "hermes", "scripts")
        self.cfg = os.path.join(self.repo, "config.yaml")

    def _declare(self, lines):
        """Only a merged config grants a write destination."""
        with open(self.cfg, "w", encoding="utf-8") as fh:
            fh.write("gate_owner: aethen22\ndefault_branch: main\n" + lines)
        merge_fixture(self.repo)

    def _merge_dir(self, dir_name, file_name, blob):
        """Add a repo dir and merge it, so the sync can install from origin/main."""
        os.makedirs(os.path.join(self.repo, dir_name), exist_ok=True)
        with open(os.path.join(self.repo, dir_name, file_name), "wb") as fh:
            fh.write(blob)
        git(self.repo, "add", dir_name)
        git(self.repo, "-c", "user.email=t@example.com", "-c", "user.name=t",
            "commit", "-q", "-m", f"merge {dir_name}")
        git(self.repo, "push", "-q", "origin", "main:main")

    def test_undeclared_repo_dir_is_never_installed(self):
        self._merge_dir("routines", "tool.py", b"not part of the surface\n")
        p, _env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertFalse(os.path.exists(os.path.join(self.rt, "tool.py")))
        self.assertFalse(os.path.exists(os.path.join(self.rt, "routines")))
        p2, _env2 = run_sync(self.repo, self.tmp, ["--check"])
        self.assertNotIn("routines/tool.py", dec(p2.stdout))     # not drift, not noise
        self.assertEqual(open(os.path.join(self.rt, "alpha.py"), "rb").read(), b"merged alpha\n")

    def test_declared_dir_installs_without_editing_code(self):
        self._merge_dir("routines", "tool.py", b"a new routine\n")
        self._declare("sync_surface:\n  scripts: runtime_scripts\n  routines: runtime_scripts\n")
        p, _env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertEqual(open(os.path.join(self.rt, "tool.py"), "rb").read(), b"a new routine\n")
        self.assertEqual(open(os.path.join(self.rt, "alpha.py"), "rb").read(), b"merged alpha\n")
        p2, _env2 = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(dec(p2.stdout).strip(), "DRIFT none")   # declared surface already matches

    def test_skill_prefix_declared_by_key_still_installs(self):
        self._declare("sync_surface:\n  skills/software-factory: skill_dir\n")
        p, _env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertEqual(open(os.path.join(self.tmp, "hermes", "skills", "software-factory",
                                           "SKILL.md"), "rb").read(), b"# merged skill\n")
        # scripts is not declared, so no repo blob lands there — only the generated marker.
        rt_files = sorted(os.listdir(self.rt))
        self.assertEqual(rt_files, ["factory-config.yaml"])
        p2, _env2 = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(dec(p2.stdout).strip(), "DRIFT none")   # marker generation is its own step

    def test_unknown_destination_key_refuses_and_copies_nothing(self):
        self._declare("sync_surface:\n  scripts: routines_dir\n")
        p, env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 1)
        err = dec(p.stderr)
        self.assertIn("SYNC-FAILED SyncRefusedError", err)
        self.assertIn("routines_dir", err)
        self.assertIn("add it under paths:", err)
        self.assertFalse(os.path.exists(os.path.join(env["HERMES_HOME"], "scripts")))

    def test_unmerged_tracked_content_in_a_declared_prefix_refuses(self):
        self._declare("sync_surface:\n  scripts: runtime_scripts\n  routines: runtime_scripts\n")
        self._merge_dir("routines", "tool.py", b"merged routine\n")
        with open(os.path.join(self.repo, "routines", "never-merged.py"), "wb") as fh:
            fh.write(b"tracked, not merged\n")
        git(self.repo, "add", "routines/never-merged.py")
        p, env = run_sync(self.repo, self.tmp)
        self.assertEqual(p.returncode, 1)
        self.assertIn("MISSING-IN-DEFAULT routines/never-merged.py", dec(p.stderr))
        self.assertFalse(os.path.exists(os.path.join(env["HERMES_HOME"], "scripts")))


class HermesSurfaceTest(unittest.TestCase):
    """#35: all writes and both live stores live inside the fake profile."""

    definitions = ("runtime/cron-tick.yaml", "runtime/cron-daily-review.yaml",
                   "runtime/hermes-config.fragment.yaml")
    skill = ("skills/strata-first/SKILL.md", "skills/strata-first/scripts/strata.py")
    roles = ("triage", "spec", "coding", "review", "adversary")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fsf35-")
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.repo = make_repo(tmp.name)
        self.src = Path(self.repo)
        self.env = sync_env(self.repo, self.tmp)
        self.progress = Path(self.env["FACTORY_PROGRESS"])
        self.home = Path(self.env["HERMES_HOME"])
        self.runtime = self.home / "runtime/software-factory"
        self.cfg = self.src / "config.yaml"
        self.live = self.home / "config.yaml"
        self.jobs = self.home / "cron/jobs.json"

    quality_files = ("docs/QUALITY-GATES.md", "docs/TOOLSET-INSTALL.md", "requirements-tools.txt",
                     "sonar-project.properties", "docker/sonarqube.yml")
    quality_scripts = ("scripts/quality_gate.py", "scripts/tool_setup.py", "scripts/quality_targets.py",
                       "scripts/quality_env.py", "scripts/quality_tools.py", "scripts/quality_sonar.py",
                       "scripts/quality_policy.py", "scripts/quality_exceptions.py", "scripts/quality_coverage.py",
                       "scripts/quality.golangci.yml", "scripts/quality.tflint.hcl", "scripts/quality.osv.toml",
                       "scripts/quality.trivyignore", "scripts/quality.trivy.rego", "scripts/quality.semgrep.yaml",
                       "scripts/policies/quality.rego")

    def fixture(self, omit=()):
        role_files = [f"skills/factory-{role}/SKILL.md" for role in self.roles]
        for name in (*self.definitions, *self.skill, *role_files, *self.quality_files,
                     *self.quality_scripts, ".env.example", "config.yaml"):
            if name in omit:
                continue
            path = self.src / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(Path(ROOT, name).read_bytes())
        merge_fixture(self.repo)
        self.jobs.parent.mkdir(parents=True)
        self.live.write_bytes(Path(ROOT, self.definitions[2]).read_bytes())
        # Built from EXPECTED_JOBS, not from the definitions under test (#35 F7): deriving the
        # live store made every field comparison a tautology, so dropping or renaming a field
        # could never fail. Only the prompt text is mirrored - a live job carries its own
        # prompt - and prompt content is pinned by phrases in test_head_pins_....
        jobs = []
        for name in self.definitions[:2]:
            declared = sync_mod.factory_config.parse_config(Path(ROOT, name))["job"]
            expected = EXPECTED_JOBS[declared["name"]]
            self.assertEqual(job_fields(declared, expected), dict(expected),
                             f"{name} disagrees with EXPECTED_JOBS")
            job = {"name": declared["name"],
                   "schedule": {"kind": expected["schedule_kind"],
                                "minutes": expected.get("schedule_minutes"),
                                "expr": expected.get("schedule_expr"),
                                "display": expected["schedule_display"]},
                   "skills": list(expected["skills"]), "model": expected["model"],
                   "provider": expected["provider"], "script": expected["script"],
                   "monitor_script": expected["monitor_script"],
                   "deliver": expected["deliver"], "enabled": expected["enabled"],
                   "workdir": self.repo,
                   "prompt": declared["prompt"].replace("{repo_root}", self.repo).strip()}
            jobs.append(job)
        self.jobs.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")

    def cli(self, *args, status=0, role="orchestrator"):
        p, _ = run_sync(self.repo, self.tmp, args, role)
        self.assertEqual(p.returncode, status, dec(p.stderr) + dec(p.stdout))
        return dec(p.stderr if status else p.stdout).strip()

    def blob(self, path):
        ok, data = sync_mod._git(self.repo, ["show", "origin/main:" + path])
        self.assertTrue(ok, data)
        return data

    def mapping(self, target, key="innocent", source="runtime"):
        self.cfg.write_text(f"gate_owner: aethen22\npaths:\n  {key}: '{target}'\n"
                            f"sync_surface:\n  scripts: runtime_scripts\n  {source}: {key}\n",
                            encoding="utf-8")
        merge_fixture(self.repo)

    def no_install(self):
        self.assertFalse((self.home / "scripts/alpha.py").exists())
        self.assertFalse((self.home / "scripts/factory-config.yaml").exists())
        self.assertFalse(self.progress.exists())

    def test_installed_roles_pinned_to_remote_default(self):
        self.fixture()
        shared = "skills/software-factory/SKILL.md"
        (self.src / shared).write_bytes(Path(ROOT, shared).read_bytes())
        merge_fixture(self.repo)
        extra = self.home / "skills/unrelated/SKILL.md"
        extra.parent.mkdir(parents=True)
        extra.write_bytes(b"not ours")
        before = self.live.read_bytes(), self.jobs.read_bytes()
        self.cli()
        cfg = scan.parse_config(self.cfg)
        for role in self.roles:
            name = f"skills/factory-{role}/SKILL.md"
            self.assertEqual((self.home / name).read_bytes(), self.blob(name))
        name = "skills/factory-review/SKILL.md"
        (self.src / name).write_bytes(b"unmerged review")
        with mock.patch.multiple(scan, REPO_ROOT=self.repo, HERMES_HOME=str(self.home)):
            for stage in scan.STAGE_NAMES:
                names, template = scan.resolve_worker_skills(cfg, stage)
                self.assertEqual(names, ["software-factory", *cfg["stage_skills"][stage]])
                self.assertIn("describes YOU", template)
            (self.home / name).write_bytes(b"unmerged review")
            with self.assertRaisesRegex(ValueError, "factory-review: stale"):
                scan.resolve_worker_skills(cfg, "review-recheck")
            self.assertIn(name, self.cli("--check"))
            self.cli()
            self.assertEqual((self.home / name).read_bytes(), self.blob(name))
            (self.home / shared).unlink()
            with self.assertRaisesRegex(ValueError, "software-factory: missing"):
                scan.resolve_worker_skills(cfg, "coding")
        self.assertEqual(extra.read_bytes(), b"not ours")
        after = self.live.read_bytes(), self.jobs.read_bytes()
        self.assertEqual(after, before)

    def test_strata_skill_and_helper_install_separately(self):
        self.fixture()
        (self.src / self.skill[0]).write_bytes(b"not merged")
        self.cli()
        for name in (*self.skill, "skills/software-factory/SKILL.md"):
            self.assertEqual((self.home / name).read_bytes(), self.blob(name))
        self.assertEqual(self.cli("--check"), "DRIFT none")

    def test_unknown_mapping_refuses_before_writing(self):
        self.cfg.write_text("gate_owner: owner\nsync_surface:\n  scripts: runtime_scripts\n"
                            "  skills/strata-first: undeclared_skill\n")
        merge_fixture(self.repo)
        self.assertIn("undeclared_skill", self.cli(status=1))
        self.no_install()

    def test_protected_roots_and_descendants(self):
        for rel in ("", "/runtime", "/runtime/private", "/runtime/software-factory-other",
                    "/cron", "/cron/jobs.json", "/config.yaml", "/.env"):
            with self.subTest(path=rel):
                self.mapping("{hermes_home}" + rel)
                line = "DESTINATION-PROTECTED runtime "
                self.assertIn(line, self.cli("--check"))
                self.assertIn(line, self.cli(status=1))
                self.no_install()
                self.assertFalse(self.home.exists())

    def test_install_and_repair_definitions_but_never_live_stores(self):
        self.fixture()
        before = self.live.read_bytes(), self.jobs.read_bytes()
        self.cli()
        for name in self.definitions:
            with self.subTest(name=name):
                path = self.runtime / Path(name).name
                self.assertEqual(path.read_bytes(), self.blob(name))
                path.write_bytes(b"# edited definition\n" + path.read_bytes())
                self.assertEqual(self.cli("--check").splitlines(), [
                    "DRIFT " + name, f"DRIFT-DETAIL {name} +1/-0 edited"])
                self.cli()
                self.assertEqual(path.read_bytes(), self.blob(name))
                self.assertEqual(self.cli("--check"), "DRIFT none")
        after = self.live.read_bytes(), self.jobs.read_bytes()
        self.assertEqual(after, before)

    def test_config_scalar_values_are_not_drift_identifiers(self):
        self.fixture()
        name = "runtime/scalars.yaml"
        (self.src / name).write_bytes(b"- old-item\n")
        (self.src / ".env.example").write_bytes(b'profile.id="first\nold-tail"\n')
        merge_fixture(self.repo)
        self.cli()
        (self.runtime / Path(name).name).write_bytes(b"- private-item\n")
        (self.runtime / ".env.example").write_bytes(b'profile.id="first\nprivate-tail"\n')
        self.assertEqual(self.cli("--user-paths").splitlines(), [
            f"DRIFT .env.example {name}", "DRIFT-DETAIL .env.example +1/-1 unnamed",
            f"DRIFT-DETAIL {name} +1/-1 unnamed"])

    def test_missing_assertion_informational_until_tracked_and_unmerged(self):
        name = self.definitions[0]
        self.fixture(omit=[name])
        self.assertIn("ASSERT-MISSING " + name, self.cli("--check"))
        self.cli()
        before = self.progress.read_bytes()
        (self.home / "scripts/alpha.py").unlink()
        (self.src / name).write_bytes(b"job: not-merged\n")
        git(self.repo, "add", name)
        check = self.cli("--check")
        self.assertIn("ASSERT-MISSING " + name, check)
        self.assertIn("MISSING-IN-DEFAULT " + name, check)
        self.assertIn("MISSING-IN-DEFAULT " + name, self.cli(status=1))
        self.assertEqual(self.progress.read_bytes(), before)
        self.assertFalse((self.home / "scripts/alpha.py").exists())

    def test_mixed_assertion_only_and_clean_pings(self):
        self.fixture()
        owner = self.home / "skills/strata-first/scripts/notes.md"
        owner.parent.mkdir(parents=True)
        owner.write_bytes(b"private")
        live = self.live.read_bytes()
        self.live.write_bytes(b"agent:\n  reasoning_effort: private\n")
        argv = [SYNC_SCRIPT, "--ping", REPO + "#35"]
        with mock.patch.dict(os.environ, self.env), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(sync_mod, "post_ping") as post, contextlib.redirect_stdout(io.StringIO()) as out:
            argv.append("--dry-run")
            sync_mod.main()
            for phrase in ("USER-CONFIG skills/strata-first/scripts/notes.md", "present (7 bytes)",
                           "ASSERTION DRIFT", "adopt-live", "change-runtime", "drift_rows=0"):
                self.assertIn(phrase, out.getvalue())
            post.assert_not_called()
            self.no_install()
            argv.pop()
            sync_mod.main()
            post.assert_called_once()
            body = post.call_args.args[1]
            self.assertTrue(body.endswith("<!-- factory-bot -->"))
            self.assertNotIn("private", body + self.progress.read_text())
            rows = [json.loads(row) for row in self.progress.read_text().splitlines()]
            self.assertEqual([r["file"] for r in rows], [self.definitions[2], "skills/strata-first/scripts"])
            self.assertEqual(rows[1]["user_paths"], ["skills/strata-first/scripts/notes.md"])
            self.assertTrue(all(r["kind"] == "drift" and r["decision"] == "pending" for r in rows))
            self.assertEqual(owner.read_bytes(), b"private")
            owner.unlink()
            sync_mod.main()
            self.assertEqual(post.call_count, 2)
            self.assertIn("ASSERTION DRIFT", post.call_args.args[1])
            self.assertEqual(len(self.progress.read_text().splitlines()), 3)
            self.live.write_bytes(live)
            sync_mod.main()
            self.assertIn("comment=none", out.getvalue())
            self.assertEqual(post.call_count, 2)
            self.assertFalse(self.runtime.exists())

    def test_candidate_pins_declarations_ownership_and_strata_route(self):
        def candidate(name):
            return Path(ROOT, name).read_text(encoding="utf-8")
        cfg = sync_mod.factory_config.parse_config_text(candidate("config.yaml"))
        self.assertEqual(cfg["sync_surface"], dict(sync_mod.DEFAULT_SURFACE, **{
            **{f"skills/factory-{s}": f"{s}_skill_dir" for s in self.roles},
            "skills/strata-first": "strata_skill_dir", "runtime": "factory_runtime",
            "docs/QUALITY-GATES.md": "quality_policy", "docs/TOOLSET-INSTALL.md": "quality_install",
            "requirements-tools.txt": "quality_requirements", "sonar-project.properties": "sonar_project",
            "docker/sonarqube.yml": "sonar_compose",
            ".env.example": "factory_env_example"}))
        self.assertEqual(cfg["assert_surface"], {name: "live_jobs" if "cron-" in name else "live_config"
                                                 for name in self.definitions})
        for name in ("config.yaml", "docs/HOWTO.md", "skills/software-factory/SKILL.md",
                     "skills/software-factory/references/control-plane.md"):
            text = candidate(name)
            for term in ("#35 routines and runtimes exception", "daily-review", "post-merge",
                         "assert_surface", "factory_env_example", "runtime/software-factory/", "--ping"):
                self.assertIn(term, text, name)
        for name in self.definitions[:2]:
            job = sync_mod.factory_config.parse_config_text(candidate(name))["job"]
            self.assertEqual(job_fields(job, EXPECTED_JOBS[job["name"]]),
                             dict(EXPECTED_JOBS[job["name"]]), name)   # F7: fields pinned here
            self.assertIn("{repo_root}", job["prompt"])
            self.assertNotIn("C:/github", job["prompt"])
            # F7: the prompt is pinned by behaviour it orders, not just by path tokens.
            lowered = job["prompt"].lower()
            if name == TICK_NAME:
                self.assertIn("<!-- factory-bot -->", job["prompt"], name)
            for phrase in (("git fetch origin", "merge --ff-only", "--launch-pending",
                           "never spawn a second worker", "strata-local only")
                           if name == TICK_NAME else
                           ("daily-report.json", "never run sync-runtime.py --ping",
                            "at most three")):
                self.assertIn(phrase, lowered, f"{name}: prompt must order {phrase}")
            self.assertNotIn("notify=true", lowered, name)      # unavailable in cron
            self.assertNotRegex(lowered, r"run-budget\s+\d+", name)   # no job budgets
        self.assertNotRegex(candidate(".env.example"), r"(?m)^\s*GH_TOKEN=")
        self.assertNotIn("scripts/factory-config.yaml", git(ROOT, "ls-tree", "-r", "--name-only", "HEAD").splitlines())
        self.assertIn("${HERMES_SKILL_DIR}", candidate(self.skill[0]))
        route = sync_mod.factory_config.parse_config_text(candidate(self.definitions[2]))["providers"]["strata-local"]
        pins = {n.targets[0].id: ast.literal_eval(n.value) for n in ast.parse(candidate(self.skill[1])).body
                if isinstance(n, ast.Assign)}
        self.assertEqual((pins["ENDPOINT"], pins["MODEL"]), (route["base_url"], route["model"]))

    def test_quality_surface_installs_only_merged_bytes(self):
        self.fixture()
        self.cli()
        for name in self.quality_files:
            self.assertEqual((self.runtime / name).read_bytes(), self.blob(name))
        for name in (*self.quality_scripts, "skills/factory-coding/SKILL.md",
                     "skills/factory-review/SKILL.md"):
            self.assertEqual((self.home / name).read_bytes(), self.blob(name))
        self.assertEqual(self.cli("--check"), "DRIFT none")

    def test_template_is_one_file_not_a_directory_or_owner_file(self):
        self.fixture()
        sentinel = self.home / ".env"
        sentinel.write_bytes(b"fixture only")
        self.cli()
        template = self.runtime / ".env.example"
        self.assertTrue(template.is_file())
        template.write_bytes(b"EXTRA_FIELD=fixture-only\n" + template.read_bytes())
        self.assertEqual(self.cli("--check").splitlines(), [
            "DRIFT .env.example", "DRIFT-DETAIL .env.example +1/-0 EXTRA_FIELD"])
        self.assertEqual(self.cli(), "synced .env.example")
        self.assertEqual(template.read_bytes(), self.blob(".env.example"))
        self.assertEqual(sentinel.read_bytes(), b"fixture only")
        self.assertEqual(self.cli("--check"), "DRIFT none")

    def test_owner_extras_vs_tracked_unmerged_counterparts(self):
        self.fixture()
        self.cli()
        for root in (self.runtime, self.home / "skills/strata-first"):
            for suffix in ("py", "md", "yaml", "bak"):
                (root / ("notes." + suffix)).write_bytes(b"owner")
        self.cli()
        check = self.cli("--check")
        self.assertEqual(check.count("USER-CONFIG "), 8)
        for root, prefix, name in ((self.runtime, "runtime", "new.yaml"),
                                   (self.home / "skills/strata-first", "skills/strata-first", "new.py")):
            self.assertEqual((root / "notes.py").read_bytes(), b"owner")
            rel = prefix + "/" + name
            (self.src / rel).write_bytes(b"ahead")
            git(self.repo, "add", rel)
            (root / name).write_bytes(b"ahead")
            self.assertIn("STRAY-RUNTIME " + rel, self.cli("--check"))
            self.assertIn("STRAY-RUNTIME " + rel, self.cli(status=1))

    def test_preflight_guards_aliases_escapes_redirects_and_collisions(self):
        (self.src / "template").write_bytes(b"example")
        for target in ("{hermes_home}/../outside", "{repo_root}/outside", "{hermes_home}/scripts/../config.yaml",
                       "{hermes_home}/scripts/alpha.py", "{hermes_home}/scripts/factory-config.yaml",
                       "{hermes_home}/cron/jobs.json"):
            with self.subTest(target=target):
                self.mapping(target, source="template")
                self.assertIn("DESTINATION-PROTECTED", self.cli(status=1))
                self.no_install()
        self.mapping("{hermes_home}/templates/example", source="template")
        self.home.mkdir()
        outside = self.src / "outside"
        outside.mkdir()
        link = self.home / "templates"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(outside)],
                           capture_output=True, check=True)
        else:
            link.symlink_to(outside, target_is_directory=True)
        self.assertIn("DESTINATION-PROTECTED template", self.cli("--check"))
        self.assertIn("DESTINATION-PROTECTED template", self.cli(status=1))
        self.assertEqual(list(outside.iterdir()), [])
        self.no_install()

    def test_runtime_exception_is_bound_to_the_declared_mapping(self):
        """#35 F3: reaching runtime/software-factory needs the approved source prefix, not a
        destination that happens to spell it."""
        (self.src / "template").write_bytes(b"example")
        self.mapping("{hermes_home}/runtime/software-factory", key="innocent", source="template")
        for line in ("DESTINATION-PROTECTED template", ):
            self.assertIn(line, self.cli("--check"))
            self.assertIn(line, self.cli(status=1))
        self.no_install()
        self.assertFalse(self.runtime.exists())

    def test_marker_redirected_into_runtime_is_protected(self):
        """#35 F3: the generated marker is never runtime-definition content, so a redirected
        runtime_scripts refuses instead of copying scripts and the marker into that subtree."""
        self.mapping("{hermes_home}/runtime/software-factory", key="runtime_scripts",
                     source="scripts")
        self.assertIn("DESTINATION-PROTECTED marker", self.cli(status=1))
        self.assertFalse((self.runtime / "factory-config.yaml").exists())
        self.assertFalse((self.runtime / "alpha.py").exists())
        self.no_install()

    def test_one_protected_mapping_hides_no_other_diagnostics(self):
        """#35 F5: install still refuses globally, but --check audits every validated path."""
        self.fixture()
        self.cli()
        rows_before = self.progress.read_text().count('"kind": "sync"')
        owner = self.runtime / "notes.md"
        owner.write_bytes(b"owner file")
        cfg = self.cfg.read_text()
        self.cfg.write_text(cfg + "paths:\n  bad: '{hermes_home}/runtime/private'\n"
                            "  factory_runtime: '{hermes_home}/runtime/software-factory'\n"
                            "  factory_env_example: '{factory_runtime}/.env.example'\n"
                            "  live_config: '{hermes_home}/config.yaml'\n"
                            "  live_jobs: '{hermes_home}/cron/jobs.json'\n"
                            "sync_surface:\n  scripts: runtime_scripts\n"
                            "  skills/software-factory: skill_dir\n  runtime: factory_runtime\n"
                            "  .env.example: factory_env_example\n  template: bad\n")
        merge_fixture(self.repo)
        (self.src / "template").write_bytes(b"example")
        git(self.repo, "add", "template")
        check = self.cli("--check")
        self.assertIn("DESTINATION-PROTECTED template", check)
        self.assertIn("USER-CONFIG runtime/notes.md", check)   # owner file under the granted dest
        self.assertIn("DRIFT", check)
        private = self.home / "runtime" / "private"
        self.assertEqual(sorted(os.listdir(private)) if private.exists() else [], [])
        self.assertEqual(owner.read_bytes(), b"owner file")
        self.assertIn("DESTINATION-PROTECTED template", self.cli(status=1))
        self.assertEqual(self.progress.read_text().count('"kind": "sync"'), rows_before)

    def test_worker_and_unprivileged_contexts_read_no_live_store(self):
        """#35 F2: authority is code, not prose. The daily audit keeps its read-only access."""
        self.fixture()
        drifted = self.live.read_bytes().replace(b"http://127.0.0.1:47831/v1",
                                                 b"http://127.0.0.1:9/v1")
        self.live.write_bytes(drifted)
        audited = self.cli("--check", role="audit")
        self.assertIn("ASSERT-DRIFT runtime/hermes-config.fragment.yaml "
                      "providers.strata-local.base_url", audited)
        quiet = self.cli("--check", role="unprivileged")
        self.assertNotIn("ASSERT-DRIFT", quiet)
        for name in self.definitions:
            self.assertIn("AUDIT-SKIPPED " + name, quiet)
        self.assertEqual(self.live.read_bytes(), drifted)     # read-only either way
        for role in ("unprivileged", "worker"):
            self.assertIn("--ping requires the orchestrator context",
                          self.cli("--ping", REPO + "#35", status=1, role=role))
            self.assertIn("--ping requires the orchestrator context",
                          self.cli("--ping", REPO + "#35", "--dry-run", status=1, role=role))
        self.assertIn("install requires the orchestrator context",
                      self.cli(status=1, role="unprivileged"))
        self.assertFalse(self.runtime.exists())
        self.assertFalse(self.progress.exists())


    def test_unmerged_mapping_refuses_and_dirty_definitions_cannot_mask_live_drift(self):
        self.fixture()
        cfg = self.cfg.read_bytes()
        self.cfg.write_bytes(cfg.replace(b"/skills/strata-first", b"/skills/wrong"))
        self.assertIn("unmerged paths", self.cli(status=1))
        self.no_install()
        self.cfg.write_bytes(cfg)
        git(self.repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        name = self.definitions[2]
        dirty = self.live.read_bytes().replace(b"effort: max", b"effort: low")
        self.live.write_bytes(dirty)
        self.runtime.mkdir(parents=True)
        installed = self.runtime / Path(name).name
        installed.write_bytes(dirty)
        (self.src / name).write_bytes(dirty)
        git(self.repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qam", "local only")
        with mock.patch.dict(os.environ, self.env):
            result = sync_mod.sync()
        self.assertEqual(result["sha"], git(self.repo, "rev-parse", "origin/main"))
        self.assertEqual(result["assertions"], [f"ASSERT-DRIFT {name} agent.reasoning_effort expected=max live=low"])
        self.assertEqual(installed.read_bytes(), self.blob(name))
        self.assertEqual(self.live.read_bytes(), dirty)


class UserConfigOwnershipTest(unittest.TestCase):
    """#27 §2: runtime content the repo never installed is USER-CONFIG — never written, never a
    refusal, so a user's own file cannot block merged upgrades forever."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-usercfg27-")
        self.repo = make_repo(self.tmp)
        self.rt = os.path.join(self.tmp, "hermes", "scripts")
        self.hook = os.path.join(self.rt, "hooks", "myhook.py")
        self.legacy = os.path.join(self.rt, "factory-scan.py.orig")
        os.makedirs(os.path.join(self.rt, "hooks"), exist_ok=True)
        with open(self.hook, "wb") as fh:
            fh.write(b"user hook, must survive every sync\n")
        with open(self.legacy, "wb") as fh:
            fh.write(b"backup the owner kept\n")

    def test_user_files_never_refuse_and_never_enter_stray(self):
        p, _env = run_sync(self.repo, self.tmp)          # sync must succeed, not refuse
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        p2, _env2 = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(p2.returncode, 0, dec(p2.stderr))
        out = dec(p2.stdout)
        self.assertIn("USER-CONFIG scripts/hooks/myhook.py", out)
        self.assertIn("USER-CONFIG scripts/factory-scan.py.orig", out)
        self.assertNotIn("STRAY-RUNTIME", out)
        self.assertEqual(open(self.hook, "rb").read(), b"user hook, must survive every sync\n")
        self.assertEqual(open(self.legacy, "rb").read(), b"backup the owner kept\n")

    def test_check_lists_user_config_sorted_and_is_byte_stable(self):
        first, _e1 = run_sync(self.repo, self.tmp, ["--check"])
        second, _e2 = run_sync(self.repo, self.tmp, ["--check"])
        self.assertEqual(dec(first.stdout), dec(second.stdout))    # repeat ticks identical
        out = dec(first.stdout)
        lines = [l for l in out.splitlines() if l.startswith("USER-CONFIG")]
        self.assertEqual(lines, sorted(lines))
        self.assertEqual(len(lines), 2)
        self.assertNotIn("2026", out)                              # no timestamps in reports

    def test_repo_owned_divergent_runtime_file_still_refuses(self):
        """Ownership rule keeps STRAY strict: a .py in a dir the default branch has is repo-owned."""
        with open(os.path.join(self.rt, "ghost.py"), "wb") as fh:
            fh.write(b"runtime ahead of main\n")
        p, _env = run_sync(self.repo, self.tmp, ["--check"])
        self.assertIn("STRAY-RUNTIME scripts/ghost.py", dec(p.stdout))
        self.assertIn("USER-CONFIG scripts/hooks/myhook.py", dec(p.stdout))
        p2, env2 = run_sync(self.repo, self.tmp)
        self.assertEqual(p2.returncode, 1)
        self.assertIn("STRAY-RUNTIME scripts/ghost.py", dec(p2.stderr))
        self.assertFalse(os.path.exists(os.path.join(env2["HERMES_HOME"], "skills")))


class DriftPingTest(unittest.TestCase):
    """#27 §3: the factory asks the owner instead of deciding — bot-marked report, drift log
    line, and zero writes to user-owned paths."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf-ping27-")
        self.repo = make_repo(self.tmp)
        self.rt = os.path.join(self.tmp, "hermes", "scripts")
        self.hook = os.path.join(self.rt, "hooks", "myhook.py")
        os.makedirs(os.path.join(self.rt, "hooks"), exist_ok=True)
        self.before = b"user hook, untouched by a ping\n"
        with open(self.hook, "wb") as fh:
            fh.write(self.before)

    def test_dry_run_report_is_bot_marked_and_names_the_decision(self):
        p, _env = run_sync(self.repo, self.tmp, ["--ping", f"{REPO}#27", "--dry-run"])
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        out = dec(p.stdout)
        lines = out.splitlines()
        self.assertEqual(lines[-1], f"drift-pinged item={REPO}#27 user_config=1 "
                                    "dry-run=yes drift_rows=0")
        self.assertEqual(lines[-2], "<!-- factory-bot -->")        # marker must be the last body line
        self.assertIn("USER-CONFIG scripts/hooks/myhook.py", out)
        self.assertIn("keep-runtime", out)
        self.assertIn("adopt-repo", out)
        self.assertIn("absent from origin/main", out)
        self.assertIn("present (", out)                            # runtime state, size only

    def test_ping_appends_one_kind_drift_line_per_root(self):
        """A real ping logs; the row format is pinned in-process so no gh is ever invoked."""
        old_env = dict(os.environ)
        env = sync_env(self.repo, self.tmp)
        os.environ.update(env)
        try:
            self.assertFalse(os.path.exists(env["FACTORY_PROGRESS"]))
            result = sync_mod.sync(check_only=True)
            n = sync_mod.log_drift(f"{REPO}#27", result, result["destinations"],
                                   env["FACTORY_PROGRESS"])
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        self.assertEqual(n, 1)
        rows = [json.loads(l) for l in open(env["FACTORY_PROGRESS"], encoding="utf-8")
                if l.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "drift")
        self.assertEqual(rows[0]["item"], f"{REPO}#27")
        self.assertEqual(rows[0]["file"], "scripts/hooks")
        self.assertEqual(rows[0]["user_paths"], ["scripts/hooks/myhook.py"])
        self.assertEqual(rows[0]["decision"], "pending")
        self.assertEqual(rows[0]["repo_state"], "absent from origin/main")
        self.assertTrue(rows[0]["runtime_state"].startswith("present ("))

    def test_grouped_ping_and_log_use_the_same_roots(self):
        Path(self.rt, "hooks/other.js").write_text("private content")
        env = sync_env(self.repo, self.tmp)
        with mock.patch.dict(os.environ, env), mock.patch.object(sync_mod, "post_ping") as post, \
                mock.patch.object(sys, "argv", [SYNC_SCRIPT, "--ping", REPO + "#55"]):
            sync_mod.main()
        body = post.call_args.args[1]
        self.assertTrue(body.endswith("\n<!-- factory-bot -->"))
        self.assertEqual(body.count("USER-CONFIG "), 1)
        self.assertIn("USER-CONFIG scripts/hooks files=2 example=scripts/hooks/myhook.py", body)
        log = Path(env["FACTORY_PROGRESS"]).read_text()
        self.assertNotIn("private content", body + log)
        [row] = [json.loads(line) for line in log.splitlines()]
        self.assertEqual(row["file"], "scripts/hooks")
        self.assertEqual(row["user_paths"], ["scripts/hooks/myhook.py", "scripts/hooks/other.js"])

    def test_dry_run_appends_no_drift_rows(self):
        """#29 F1: --dry-run previews the report and is side-effect-free on the job log, so a
        preview cannot inflate daily-review's pending_user_decisions."""
        p, env = run_sync(self.repo, self.tmp, ["--ping", f"{REPO}#27", "--dry-run"])
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertFalse(os.path.exists(env["FACTORY_PROGRESS"]))
        self.assertIn("dry-run=yes drift_rows=0", dec(p.stdout))

    def test_ping_with_no_user_owned_drift_posts_no_comment(self):
        """#29 F2: nothing user-owned -> no decision to ask for, so no comment and no rows."""
        shutil.rmtree(os.path.join(self.rt, "hooks"))
        posts = []
        old_env = dict(os.environ)
        old_post = sync_mod.post_ping
        old_argv = sys.argv
        sync_mod.post_ping = lambda item, body: posts.append((item, body)) or True
        sys.argv = ["sync-runtime.py", "--ping", f"{REPO}#27"]
        os.environ.update(sync_env(self.repo, self.tmp))
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                sync_mod.main()
        finally:
            sync_mod.post_ping, sys.argv = old_post, old_argv
            os.environ.clear()
            os.environ.update(old_env)
        self.assertEqual(posts, [])
        self.assertEqual(buf.getvalue().strip(),
                         f"drift-pinged item={REPO}#27 user_config=0 comment=none")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "progress.jsonl")))

    def test_ping_writes_nothing_to_user_owned_paths(self):
        run_sync(self.repo, self.tmp, ["--ping", f"{REPO}#27", "--dry-run"])
        self.assertEqual(open(self.hook, "rb").read(), self.before)
        # and the runtime scripts dir gained no repo blobs either: ping runs the check path
        self.assertFalse(os.path.exists(os.path.join(self.rt, "alpha.py")))

    def test_ping_without_an_item_is_a_clear_failure(self):
        p, _env = run_sync(self.repo, self.tmp, ["--ping", "not-an-item"])
        self.assertEqual(p.returncode, 1)
        self.assertIn("--ping needs an item like repo#issue", dec(p.stderr))


class SecretHygieneTest(unittest.TestCase):
    """#27 §5: the template is committed, a real .env can never be, and no secret lands in git."""

    def test_env_example_exists_with_placeholders_only(self):
        example = os.path.join(ROOT, ".env.example")
        self.assertTrue(os.path.isfile(example))
        text = open(example, encoding="utf-8").read()
        for var in ("HERMES_HOME", "GH_PROJECTS_TOKEN", "FACTORY_REPO", "FACTORY_CONFIG",
                    "FACTORY_LEDGER", "FACTORY_PROGRESS"):
            self.assertIn(f"{var}=", text)
        self.assertNotIn("github_pat_", text)                      # no real PAT in the template
        self.assertNotIn("ghp_", text)

    def test_gitignore_excludes_env_but_keeps_the_example(self):
        text = open(os.path.join(ROOT, ".gitignore"), encoding="utf-8").read()
        self.assertIn(".env", text)
        self.assertIn(".env.*", text)
        self.assertIn("!.env.example", text)

    def test_no_env_file_is_tracked(self):
        tracked = git(ROOT, "ls-files")
        self.assertNotIn(".env", tracked.splitlines())
        self.assertIn(".env.example", tracked.splitlines())


class RuntimeContentIsRepoContentTest(unittest.TestCase):
    """#27 attempt 2: content the runtime actually runs must be tracked in the repo. Guidance
    that lives only under $HERMES_HOME is reverted by the next sync, so the repo blob - not the
    working tree - is the contract, and the generated marker must never become a repo blob.

    These pins read HEAD, the branch's own tracked blob (the merge candidate under review).
    A `origin/main:` pin would be red on this branch - main has no spawn-ordering rule yet -
    while the guarantee it aims at is enforced by the install path itself: sync reads default
    blobs and refuses on MISSING-IN-DEFAULT, pinned by
    SyncFromDefaultBranchTest.test_skill_guidance_installs_from_default_and_branch_only_guidance_refuses."""

    def test_repo_skill_md_carries_the_spawn_ordering_rule(self):
        blob = git(ROOT, "show", "HEAD:skills/software-factory/SKILL.md")
        self.assertIn("Spawn ordering", blob)
        self.assertIn("before any other scan invocation in the same tick", blob)
        self.assertIn("Never run the monitor before the ledger reflects your own spawns", blob)
        self.assertIn("runs/<key>-<stage>-<n>.out", blob)
        # An interim note is a runtime patch: tracked guidance is permanent, so the tag must go.
        self.assertNotIn("not in main yet", blob)

    def test_repo_blobs_keep_the_drift_ping_orchestrator_only(self):
        """#27 adversary F2: a stage worker must not run --ping. The rule has to be in the blob
        workers actually load (SKILL.md), not only in the on-demand reference."""
        blob = git(ROOT, "show", "HEAD:skills/software-factory/SKILL.md")
        self.assertIn("orchestrator-only", blob)
        self.assertIn("a stage worker never runs it, not even with `--dry-run`", blob)
        ref = git(ROOT, "show", "HEAD:skills/software-factory/references/control-plane.md")
        self.assertIn("Workers never run `--ping`", ref)
        # #45 S4: specs no longer live in the remote repo, so the rule is checked in the
        # loaded skill/reference blobs only - docs/specs/ must be untracked.
        self.assertEqual(git(ROOT, "ls-files", "--", "docs/specs"), "")
        self.assertIn("docs/specs/", Path(ROOT, ".gitignore").read_text(encoding="utf-8"))

    def test_repo_skill_md_documents_generated_marker_and_tracked_guidance(self):
        blob = git(ROOT, "show", "HEAD:skills/software-factory/SKILL.md")
        self.assertIn("factory-config.yaml", blob)
        self.assertIn("generated", blob)

    def test_marker_is_generated_and_never_tracked(self):
        tracked = git(ROOT, "ls-files", "--", "scripts").splitlines()
        self.assertIn("scripts/sync-runtime.py", tracked)
        self.assertNotIn("scripts/factory-config.yaml", tracked)

    def test_check_reports_marker_missing_then_sync_generates_it(self):
        tmp = tempfile.mkdtemp(prefix="fsf-marker27-")
        repo = make_repo(tmp)
        rt = os.path.join(tmp, "hermes", "scripts")
        marker = os.path.join(rt, sync_mod.factory_config.MARKER_NAME)
        p, _env = run_sync(repo, tmp, ["--check"])
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        out = dec(p.stdout)
        self.assertIn(f"MARKER-MISSING {sync_mod.factory_config.MARKER_NAME}", out)
        self.assertNotIn("MARKER-DRIFT", out)
        self.assertNotIn(f"USER-CONFIG scripts/{sync_mod.factory_config.MARKER_NAME}", out)
        self.assertFalse(os.path.isfile(marker))                 # check writes nothing
        p2, _env2 = run_sync(repo, tmp)
        self.assertEqual(p2.returncode, 0, dec(p.stderr))
        ok, blob = sync_mod._git(repo, ["show", "origin/main:config.yaml"])
        self.assertTrue(ok, blob)
        self.assertEqual(open(marker, "rb").read(), blob)        # marker == merged config bytes
        p3, _env3 = run_sync(repo, tmp, ["--check"])
        self.assertNotIn("MARKER-", dec(p3.stdout))              # generated -> no report line

    def test_marker_drift_is_diagnosed_and_never_refuses(self):
        tmp = tempfile.mkdtemp(prefix="fsf-markerdrift27-")
        repo = make_repo(tmp)
        rt = os.path.join(tmp, "hermes", "scripts")
        marker = os.path.join(rt, sync_mod.factory_config.MARKER_NAME)
        os.makedirs(rt, exist_ok=True)
        with open(marker, "wb") as fh:
            fh.write(b"gate_owner: someone-else\n")
        p, _env = run_sync(repo, tmp, ["--check"])
        self.assertEqual(p.returncode, 0, dec(p.stderr))
        self.assertIn("MARKER-DRIFT", dec(p.stdout))
        p2, _env2 = run_sync(repo, tmp)                          # marker drift never blocks a sync
        self.assertEqual(p2.returncode, 0, dec(p.stderr))
        ok, blob = sync_mod._git(repo, ["show", "origin/main:config.yaml"])
        self.assertTrue(ok, blob)
        self.assertEqual(open(marker, "rb").read(), blob)


class StageWorkerWorktreeBoundaryTest(unittest.TestCase):
    """#35 F2: a detached worker is identified structurally, so its own environment cannot
    promote it - FACTORY_REPO pointing at the control plane and FACTORY_ORCHESTRATOR=1 both lie."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fsf35-worker-")
        self.repo = make_repo(self.tmp)
        self.wt = os.path.join(self.repo, "runs", "wt-aethen22org-software-factory-1")
        os.makedirs(self.wt)

    def test_worker_worktree_refuses_install_and_ping_with_the_marker_set(self):
        env = sync_env(self.repo, self.tmp)      # orchestrator marker present
        self.assertEqual(env["FACTORY_ORCHESTRATOR"], "1")
        for args in ([], ["--ping", f"{REPO}#35"], ["--ping", f"{REPO}#35", "--dry-run"]):
            p = subprocess.run([sys.executable, SYNC_SCRIPT, *args], env=env, cwd=self.wt,
                               capture_output=True)
            self.assertEqual(p.returncode, 1, dec(p.stdout))
            err = dec(p.stderr)
            self.assertIn("SYNC-FAILED SyncRefusedError", err)
            self.assertIn("role=worker", err)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "hermes")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "progress.jsonl")))


if __name__ == "__main__":
    unittest.main()
