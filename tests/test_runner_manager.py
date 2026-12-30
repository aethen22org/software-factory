"""The launcher never needs a live Docker daemon or GitHub in these tests."""
import asyncio
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SPEC = importlib.util.spec_from_file_location("runner_manager", SCRIPTS / "runner-manager.py")
runner = importlib.util.module_from_spec(SPEC)
sys.path.insert(0, str(SCRIPTS))
try:
    SPEC.loader.exec_module(runner)
finally:
    sys.path.pop(0)

HEAD = "a" * 40
MAIN = "c" * 40
PIN = hashlib.sha256(b"approved").hexdigest()
JIT = {"runner": {"id": 37}, "encoded_jit_config": "private"}
PRODUCT = "aethen22org/example"
watch = runner.factory_watch


class InstalledWatchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        self.scripts = home / "scripts"
        self.scripts.mkdir()
        self.state = home / "state"
        self.jobs = home / "cron" / "jobs.json"
        self.jobs.parent.mkdir()
        self.marker = self.scripts / runner.factory_config.MARKER_NAME
        self.marker.write_text(f"gate_owner: owner\nci_repositories:\n  {runner.REPO}: {PIN}\n")
        for script in (*watch.JOBS, watch.MANAGER):
            (self.scripts / script).touch()
        self.tick = {"name": "software-factory-tick", "monitor_script": "factory-scan.py", "enabled": True}
        self.daily = {"name": "software-factory-daily-review", "script": "daily-review-job.py", "enabled": False}
        self.save_jobs()
        self.argv = [str(self.scripts / self.tick["monitor_script"])]
        for context in (
            patch.object(watch, "SCRIPTS", self.scripts),
            patch.object(sys, "argv", self.argv),
            patch.dict(os.environ, {"HERMES_HOME": str(home), "FACTORY_STATE": str(self.state),
                                    "GITHUB_ACTIONS": "", "FACTORY_STAGE_WORKER": "",
                                    "FACTORY_CONFIG": "", "FACTORY_REPO": ""}),
        ):
            context.start()
            self.addCleanup(context.stop)
        self.compose = home / "runtime" / "software-factory" / "runner-compose.yml"
        self.compose.parent.mkdir(parents=True)
        self.compose.touch()

    def save_jobs(self):
        self.jobs.write_text(json.dumps({"jobs": [self.tick, self.daily]}))

    @patch.object(watch, "_start")
    def test_only_installed_enabled_jobs_renew(self, start):
        for args in ([str(SCRIPTS / "factory-scan.py")], self.argv + ["--check"],
                     [str(self.scripts / "daily-review.py")], [str(self.scripts / "daily-review-job.py")]):
            with patch.object(sys, "argv", args):
                watch.touch()
        for key in ("FACTORY_STAGE_WORKER", "GITHUB_ACTIONS"):
            with patch.dict(os.environ, {key: "1"}):
                watch.touch()
        self.jobs.write_text("invalid")
        watch.touch()
        self.jobs.write_text(json.dumps({"jobs": [self.tick, self.tick]}))
        watch.touch()
        self.tick["state"] = "paused"
        self.save_jobs()
        watch.touch()
        start.assert_not_called()
        self.assertFalse(self.state.exists())
        self.daily["enabled"] = True
        self.save_jobs()
        with patch.object(sys, "argv", [str(self.scripts / self.daily["script"])]):
            watch.touch()
        start.assert_called_once_with()
        self.assertEqual(watch.active_pin(), PIN)
        self.daily["enabled"] = False
        self.save_jobs()
        self.assertIsNone(watch.active_pin())

    @patch.object(watch, "_start")
    def test_heartbeat_renews_under_lock_and_retries_after_outage(self, start):
        start.side_effect = [OSError("unavailable"), None]
        with patch.object(watch.time, "time", return_value=1000) as now:
            watch.touch()
            self.assertEqual(watch.active_pin(), PIN)
            now.return_value += watch.HEARTBEAT_SECONDS + 1
            self.assertIsNone(watch.active_pin())
            with runner.factory_config.file_lock(self.state / "runner-manager.lock"):
                watch.touch()
                self.assertEqual(watch.active_pin(), PIN)
                self.assertEqual(start.call_count, 1)
            watch.touch()
            self.assertEqual(start.call_count, 2)
            self.marker.unlink()
            watch.touch()
            self.assertIsNone(watch.active_pin())
            self.assertEqual(start.call_count, 2)

    @patch.object(watch, "_start")
    @patch.object(runner.host_cli, "run", return_value="linux")
    @patch.object(runner, "api")
    def test_factory_uses_only_installed_pin_and_compose(self, api, docker, start):
        api.return_value = {"full_name": runner.REPO, "private": True,
                            "permissions": {"admin": True}, "enabled": True}
        self.assertIsNone(runner.preflight(runner.REPO, factory=True))
        with self.assertRaises(RuntimeError):
            runner.preflight(PRODUCT, factory=True)
        api.assert_not_called()
        watch.touch()
        self.assertEqual(runner.preflight(runner.REPO, factory=True), PIN)
        self.assertIn(str(self.compose), docker.call_args_list[0].args[0])
        self.assertIn(str(ROOT / "runtime" / "runner-compose.yml"), runner.compose_args(False))
        self.compose.unlink()
        self.assertIsNone(runner.preflight(runner.REPO, factory=True))

    @patch.object(watch, "_start")
    @patch.object(runner, "queued_lane", return_value="factory-ci")
    @patch.object(runner, "register", return_value=JIT)
    @patch.object(runner.host_cli, "run")
    def test_pause_during_startup_retires_lane_before_registration(self, docker, register, queue, start):
        watch.touch()

        def pause(cmd):
            if "up" in cmd:
                self.tick["enabled"] = False
                self.save_jobs()

        docker.side_effect = pause
        runner.launch(runner.REPO, "factory-ci", PIN, factory=True)
        register.assert_not_called()
        self.assertEqual(docker.call_args.args[0][-2:], ["down", "--volumes"])

    @patch.object(watch, "_start")
    @patch.object(runner, "preflight", return_value=None)
    def test_slow_preflight_cannot_start_a_second_manager(self, preflight, start):
        with patch.object(sys, "argv", [watch.MANAGER, "--factory"]):
            def renew(*args, **kwargs):
                with patch.object(sys, "argv", self.argv):
                    watch.touch()
            preflight.side_effect = renew
            runner.main()
        self.assertEqual(watch.active_pin(), PIN)
        start.assert_not_called()

    @patch.object(watch, "_start")
    @patch.object(runner, "preflight", return_value=PIN)
    @patch.object(runner, "queued_lane", return_value="factory-ci")
    @patch.object(runner, "launch")
    def test_pin_change_stops_polling_after_active_job(self, launch, queue, preflight, start):
        watch.touch()

        def serve(*args, **kwargs):
            with patch.object(sys, "argv", self.argv):
                watch.touch()
            self.assertEqual(start.call_count, 1)
            self.marker.write_text(self.marker.read_text().replace(PIN, "b" * 64))

        launch.side_effect = serve
        with patch.object(sys, "argv", [watch.MANAGER, "--factory"]), patch.object(runner.time, "sleep"):
            runner.main()
        launch.assert_called_once_with(runner.REPO, "factory-ci", PIN, factory=True)
        queue.assert_called_once()

    @patch.object(watch, "active_pin", side_effect=[PIN, None, None, None, None])
    @patch.object(runner, "api", side_effect=[RuntimeError("offline"), {"busy": True}, {}, {"busy": False}])
    @patch.object(runner.host_cli, "_start")
    @patch.object(asyncio, "wait")
    def test_expired_lease_retires_only_confirmed_idle_listener(self, poll, start, api, active):
        process = start.return_value
        process.returncode = None
        process.stdin.write = Mock()
        process.stdin.close = Mock()
        process.terminate = Mock()
        process.wait.side_effect = asyncio.Event().wait
        asyncio.run(runner.listen(runner.REPO, [], "factory-ci", JIT, smoke=False, factory_pin=PIN))
        self.assertEqual(poll.call_count, 5)
        self.assertEqual(api.call_count, 4)
        api.assert_called_with(runner.REPO, "/actions/runners/37")
        process.terminate.assert_called_once_with()

    @patch.object(watch, "active_pin", return_value=None)
    @patch.object(runner, "api", return_value={"busy": True})
    def test_paused_factory_waits_for_active_job_and_preserves_exit_code(self, api, active):
        complete = asyncio.Event()

        async def result():
            await complete.wait()
            return 9

        async def poll(tasks, timeout):
            if api.called:
                complete.set()
            await asyncio.sleep(0)

        process = Mock(wait=AsyncMock(side_effect=result))
        with patch.object(asyncio, "wait", poll):
            status = asyncio.run(runner._wait_for_runner(process, runner.REPO, 37, PIN))
        self.assertEqual(status, 9)
        process.wait.assert_awaited_once()
        api.assert_called_once()

    def test_detached_python_starts_fixed_script_in_installed_directory(self):
        marker = self.scripts / "started"
        (self.scripts / watch.MANAGER).write_text(
            "import sys, pathlib\n"
            "assert sys.argv[1:] == ['--factory']\n"
            "assert sys.flags.ignore_environment and sys.flags.no_user_site\n"
            "pathlib.Path('started').touch()\n")
        watch._start()
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(0.05)
        self.assertTrue(marker.exists())


class HostCommandTest(unittest.TestCase):
    def test_only_allowlisted_tools_and_subcommands(self):
        for args in (["sh", "-c"], ["gh", "auth"], ["docker", "image", "rm"], ["docker", "exec"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                runner.host_cli.run(args)
        with patch.object(runner.host_cli.shutil, "which", return_value="gh"):
            with self.assertRaises(RuntimeError):
                runner.host_cli.run(["gh", "api"])

    def test_api_transport_uses_real_pipes_and_redacts_errors(self):
        original = asyncio.create_subprocess_exec
        child = """import sys
data = sys.stdin.read()
assert sys.argv[1] == 'api'
assert 'private' not in sys.argv
if data:
    print(data)
else:
    print('private HTTP 404', file=sys.stderr)
    sys.exit(1)
"""

        async def fixture(binary, *args, **kwargs):
            return await original(binary, "-c", child, *args, **kwargs)

        with patch.object(runner.host_cli.shutil, "which", return_value=sys.executable), \
                patch.object(asyncio, "create_subprocess_exec", fixture):
            self.assertEqual(runner.api(PRODUCT, "/fixture", "POST", JIT), JIT)
            self.assertIsNone(runner.api(PRODUCT, "/fixture", missing_ok=True))
            with self.assertRaisesRegex(RuntimeError, "HTTP 404") as error:
                runner.api(PRODUCT, "/fixture")
            self.assertNotIn("private", str(error.exception))


class QueueTest(unittest.TestCase):
    def test_only_the_reviewed_factory_workflow_is_enrolled(self):
        cfg = runner.factory_config.parse_config(ROOT / "config.yaml")
        # A checkout must be able to reproduce the approved Git blob on Windows as well.
        workflow = (ROOT / runner.WORKFLOW).read_bytes()
        self.assertEqual(runner.factory_config.ci_workflow_pin(cfg, runner.REPO),
                         hashlib.sha256(workflow).hexdigest())
        self.assertIsNone(runner.factory_config.ci_workflow_pin(cfg, "other/unapproved"))

    def setUp(self):
        repo = {"full_name": runner.REPO}
        self.run_record = {"id": 12, "run_attempt": 2, "path": runner.WORKFLOW,
                           "event": "pull_request", "repository": repo,
                           "head_repository": repo, "head_sha": HEAD}
        self.job = {"labels": ["self-hosted", "Linux", "X64", "factory-ci"],
                    "status": "queued", "head_sha": HEAD}
        self.pull = {"head": {"repo": repo, "sha": HEAD}}
        self.pages = {
            "/actions/runs?status=queued&per_page=100": {"total_count": 0, "workflow_runs": []},
            "/actions/runs?status=in_progress&per_page=100": {"total_count": 1, "workflow_runs": [self.run_record]},
            "/actions/runs/12/attempts/2/jobs?per_page=100": {"total_count": 1, "jobs": [self.job]},
            "/pulls?state=open&base=main&per_page=100": [self.pull],
            f"/contents/{runner.WORKFLOW}?ref={HEAD}": {
                "type": "file", "path": runner.WORKFLOW, "encoding": "base64",
                "content": base64.b64encode(b"approved").decode(),
            },
        }
        self.api = patch.object(runner, "api", side_effect=lambda repo, path: self.pages[path])
        self.api.start()
        self.addCleanup(self.api.stop)

    def test_selects_only_matching_queued_lane(self):
        self.assertEqual(runner.queued_lane(runner.REPO, PIN), "factory-ci")
        self.assertIsNone(runner.queued_lane(runner.REPO, PIN, "factory-sonar"))
        self.job["labels"] = ["factory-sonar"]
        self.assertEqual(runner.queued_lane(runner.REPO, PIN), "factory-sonar")
        self.job["labels"] = ["ubuntu-latest"]
        self.assertIsNone(runner.queued_lane(runner.REPO, PIN))
        self.job.update(status="completed", labels=["factory-ci"])
        self.assertIsNone(runner.queued_lane(runner.REPO, PIN))

    def test_product_queue_uses_its_own_pin_and_identity(self):
        with self.assertRaises(RuntimeError):
            runner.queued_lane(PRODUCT, PIN)
        self.run_record["repository"]["full_name"] = PRODUCT
        self.assertEqual(runner.queued_lane(PRODUCT, PIN), "factory-ci")
        with self.assertRaises(ValueError):
            runner.queued_lane(PRODUCT, "f" * 64)

    def add_schedule(self, repo=runner.REPO, lane="factory-ci"):
        source = {"full_name": repo, "id": 21}
        record = dict(self.run_record, id=13, event="schedule", head_branch="main", head_sha=MAIN,
                      repository=source, head_repository=dict(source))
        job = dict(self.job, status="queued", head_sha=MAIN, labels=[lane])
        self.pages["/actions/runs?status=queued&per_page=100"] = {"total_count": 1, "workflow_runs": [record]}
        self.pages["/actions/runs/13/attempts/2/jobs?per_page=100"] = {"total_count": 1, "jobs": [job]}
        self.pages["/git/ref/heads/main"] = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": MAIN}}
        self.pages[f"/contents/{runner.WORKFLOW}?ref={MAIN}"] = dict(self.pages[f"/contents/{runner.WORKFLOW}?ref={HEAD}"])
        return record, job

    def test_schedule_requires_current_main_and_pinned_caller_without_a_pr(self):
        self.job["status"] = "completed"
        self.pages.pop("/pulls?state=open&base=main&per_page=100")
        self.add_schedule()
        self.assertEqual(runner.queued_lane(runner.REPO, PIN), "factory-ci")
        with self.assertRaises(ValueError):
            runner.queued_lane(runner.REPO, "0" * 64)
        self.pages["/git/ref/heads/main"]["object"]["sha"] = HEAD
        self.assertIsNone(runner.queued_lane(runner.REPO, PIN))

    def test_schedule_rejects_other_sources_and_events(self):
        self.job["status"] = "completed"
        record, job = self.add_schedule()
        for row, changes in (
            (record, {"head_branch": "release"}), (record, {"event": "push"}),
            (record, {"event": "workflow_dispatch"}), (record, {"path": ".github/workflows/other.yml"}),
            (record["head_repository"], {"id": 22}), (record["repository"], {"id": None}),
            (record["head_repository"], {"full_name": "someone/fork"}),
            (job, {"head_sha": HEAD}), (self.pages["/git/ref/heads/main"], {"ref": "refs/heads/other"}),
        ):
            with self.subTest(changes=changes), patch.dict(row, changes), self.assertRaises(RuntimeError):
                runner.queued_lane(runner.REPO, PIN)
        self.add_schedule(PRODUCT)
        with self.assertRaises(RuntimeError):
            runner.queued_lane(PRODUCT, PIN)

    def test_stale_schedule_holds_only_its_lane_and_never_qualifies_a_pr(self):
        _, scheduled = self.add_schedule(lane="factory-sonar")
        self.assertEqual(runner.queued_lane(runner.REPO, PIN, "factory-sonar"), "factory-sonar")
        self.pages["/git/ref/heads/main"]["object"]["sha"] = HEAD
        self.assertIsNone(runner.queued_lane(runner.REPO, PIN, "factory-sonar"))
        self.assertEqual(runner.queued_lane(runner.REPO, PIN), "factory-ci")
        scheduled["labels"] = ["factory-ci"]
        self.assertIsNone(runner.queued_lane(runner.REPO, PIN))
        self.pages["/pulls?state=open&base=main&per_page=100"] = []
        with self.assertRaises(RuntimeError):
            runner.queued_lane(runner.REPO, PIN)

    @patch.object(runner.host_cli, "run")
    @patch.object(runner, "register")
    def test_schedule_rechecks_main_before_registration(self, register, docker):
        self.job["status"] = "completed"
        self.add_schedule()
        lane = runner.queued_lane(runner.REPO, PIN)
        self.pages["/git/ref/heads/main"]["object"]["sha"] = HEAD
        runner.launch(runner.REPO, lane, PIN)
        register.assert_not_called()
        self.assertEqual(docker.call_args.args[0][-2:], ["down", "--volumes"])

    def test_fails_closed_before_registration(self):
        for row, changes in (
            (self.run_record, {"event": "pull_request_target"}),
            (self.run_record, {"path": ".github/workflows/other.yml"}),
            (self.run_record, {"head_repository": {"full_name": "someone/fork"}}),
            (self.job, {"labels": ["self-hosted"]}),
            (self.job, {"labels": ["factory-ci", "factory-sonar"]}),
            (self.job, {"head_sha": "b" * 40}),
            (self.pull["head"], {"sha": "c" * 40}),
            (self.pages["/actions/runs?status=queued&per_page=100"], {"total_count": 101}),
        ):
            with self.subTest(changes=changes), patch.dict(row, changes), self.assertRaises(RuntimeError):
                runner.queued_lane(runner.REPO, PIN)
        with self.assertRaises(ValueError):
            runner.queued_lane(runner.REPO, "0" * 64)
        with self.assertRaises(RuntimeError):
            runner.queued_lane(runner.REPO, None)  # smoke registration must not steal a queued job


class LifecycleTest(unittest.TestCase):
    @patch.object(runner.factory_config, "parse_config", return_value={"ci_repositories": {PRODUCT: PIN}})
    @patch.object(runner.host_cli, "run", return_value="linux\n")
    @patch.object(runner, "api")
    def test_preflight_is_limited_to_enrolled_private_repositories(self, api, docker, config):
        api.return_value = {"full_name": PRODUCT, "private": True, "permissions": {"admin": True}, "enabled": True}
        with patch.dict(runner.os.environ, {}, clear=True):
            for name in ("elsewhere/example", "aethen22org/unapproved", "aethen22org/../example"):
                with self.assertRaises(RuntimeError):
                    runner.preflight(name)
            api.assert_not_called()
            docker.assert_not_called()
            self.assertEqual(runner.preflight(PRODUCT), PIN)
            self.assertTrue(all(call.args[0] == PRODUCT for call in api.call_args_list))
            api.return_value["private"] = False
            with self.assertRaises(RuntimeError):
                runner.preflight(PRODUCT)

    @patch.object(runner.host_cli, "run")
    def test_registers_repo_scoped_jit_and_does_not_expose_api_errors(self, shell):
        shell.return_value = json.dumps(JIT)
        self.assertEqual(runner.register(runner.REPO, "example", "factory-ci"), JIT)
        self.assertIn(f"repos/{runner.REPO}/actions/runners/generate-jitconfig", shell.call_args.args[0])
        self.assertIn("factory-ci", json.loads(shell.call_args.kwargs["data"])["labels"])
        shell.side_effect = runner.host_cli.CommandFailed("gh", 1, b"HTTP 404")
        self.assertIsNone(runner.api(runner.REPO, "/example", "DELETE", missing_ok=True))
        shell.side_effect = runner.host_cli.CommandFailed("gh", 1, b"private")
        with self.assertRaises(RuntimeError) as caught:
            runner.register(runner.REPO, "example", "factory-ci")
        self.assertNotIn("private", str(caught.exception))

    @patch.object(runner.host_cli, "_start")
    @patch.object(runner, "api", return_value={"status": "online"})
    def test_listener_only_receives_config_via_stdin(self, api, popen):
        process = popen.return_value
        process.returncode = None
        process.stdin.write = Mock()
        process.stdin.close = Mock()
        process.terminate = Mock()
        asyncio.run(runner.listen(runner.REPO, ["docker", "compose"], "factory-ci", JIT, smoke=True))
        self.assertNotIn("private", str(popen.call_args))
        process.stdin.write.assert_called_once_with(b"private\n")
        process.terminate.assert_called_once()
        api.assert_called_once_with(runner.REPO, "/actions/runners/37")
        process.wait.return_value = 0
        process.returncode = 0
        asyncio.run(runner.listen(runner.REPO, ["docker", "compose"], "factory-sonar", JIT, smoke=False))
        self.assertIn("SONAR_BOOTSTRAP_PASSWORD", popen.call_args.args[0][-1])

    @patch.object(runner, "queued_lane", return_value="factory-ci")
    @patch.object(runner, "listen", side_effect=KeyboardInterrupt)
    @patch.object(runner, "register", return_value=JIT)
    @patch.object(runner, "api")
    @patch.object(runner.host_cli, "run")
    def test_always_retires_owned_resources(self, shell, api, register, listen, queue):
        with self.assertRaises(KeyboardInterrupt):
            runner.launch(runner.REPO, "factory-ci", PIN)
        up, down = [call.args[0] for call in shell.call_args_list]
        self.assertEqual(up[:up.index("up")], down[:down.index("down")])
        self.assertEqual(down[-2:], ["down", "--volumes"])
        api.assert_called_once_with(runner.REPO, "/actions/runners/37", "DELETE", missing_ok=True)
        queue.return_value = None
        runner.launch(runner.REPO, "factory-ci", PIN)
        self.assertEqual(register.call_count, 1)
        self.assertEqual(shell.call_count, 4)
        listen.side_effect = None
        runner.launch(runner.REPO, "factory-ci")
        repo, name, label = register.call_args.args
        self.assertEqual(repo, runner.REPO)
        self.assertEqual(name, label)
        self.assertNotIn(label, runner.LANES)

    @patch.object(runner.host_cli, "run", return_value="linux\n")
    @patch.object(runner, "api")
    def test_preflight_has_no_side_effects(self, api, docker):
        repo = {"full_name": runner.REPO, "private": True, "permissions": {"admin": True}, "enabled": True}
        api.return_value = repo
        with patch.dict(runner.os.environ, {}, clear=True):
            runner.preflight(runner.REPO)
            self.assertTrue(all(len(call.args) == 2 for call in api.call_args_list))
            self.assertEqual(docker.call_args_list[0].args[0][-2:], ["config", "--quiet"])
            docker.return_value = "windows\n"
            with self.assertRaises(RuntimeError):
                runner.preflight(runner.REPO)
            repo["private"] = False
            with self.assertRaises(RuntimeError):
                runner.preflight(runner.REPO)
        with patch.dict(runner.os.environ, {"GITHUB_ACTIONS": "true"}), self.assertRaises(RuntimeError):
            runner.preflight(runner.REPO)

    @patch.object(runner, "preflight")
    @patch.object(runner.factory_config, "file_lock")
    @patch.object(runner, "queued_lane")
    @patch.object(runner, "launch")
    def test_cli_registers_only_on_demand(self, launch, queue, lock, preflight):
        def cli(*args):
            with patch.object(sys, "argv", ["runner-manager.py", *args]):
                runner.main()

        cli("--check")
        preflight.assert_called_once_with(runner.REPO)
        cli("--repo", PRODUCT.upper(), "--check")
        preflight.assert_called_with(PRODUCT)
        lock.assert_not_called()
        launch.assert_not_called()
        cli("--smoke", "factory-sonar")
        launch.assert_called_once_with(runner.REPO, "factory-sonar")
        launch.reset_mock()
        queue.return_value = None
        with self.assertRaises(RuntimeError):
            cli("--once", "factory-ci")
        launch.assert_not_called()
        queue.return_value = "factory-ci"
        cli("--once", "factory-ci")
        self.assertEqual(launch.call_args.args[1], "factory-ci")
        launch.reset_mock()
        queue.side_effect = [None, "factory-sonar", KeyboardInterrupt]
        with patch.object(runner.time, "sleep"), self.assertRaises(KeyboardInterrupt):
            cli("--watch")
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(launch.call_args.args[1], "factory-sonar")
