"""The launcher never needs a live Docker daemon or GitHub in these tests."""
import asyncio
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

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
PIN = hashlib.sha256(b"approved").hexdigest()
JIT = {"runner": {"id": 37}, "encoded_jit_config": "private"}
PRODUCT = "aethen22org/example"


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
