"""Exercise the Python-only Hermes entry contracts without running a job or model."""
import io
import json
import os
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

CRON = Path(__file__).resolve().parents[1] / "src" / "cron"
RELAY = str(CRON / "hermes_review.py")


class EntryTests(unittest.TestCase):
    def test_cron_adapters_propagate_exit_code_and_arguments(self):
        for command in ("factory-scan", "daily-review-job"):
            binary = "factory.exe" if os.name == "nt" else "factory"
            proc = MagicMock(wait=AsyncMock(return_value=6))
            with patch.object(sys, "path", [str(CRON), *sys.path]), patch.object(sys, "argv", ["entry", "--example"]), \
                 patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)) as start:
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path(str(CRON / (command + ".py")), run_name="__main__")
            self.assertEqual(result.exception.code, 6)
            start.assert_awaited_once_with(CRON.parent / "runtime" / "software-factory" / "bin" / binary,
                                           command, "--example")

    def test_pilot_rejects_host(self):
        with patch.dict(os.environ, {"HERMES_HOME": "outside"}), self.assertRaises(SystemExit):
            runpy.run_path(RELAY)

    def test_pilot_text_only(self):
        module = MagicMock()
        agent = module.AIAgent.return_value
        agent.tools = []
        agent.run_conversation.return_value = {"final_response": "advice"}
        stdin = MagicMock()
        stdin.buffer = io.BytesIO(b'"prompt"\n{}\n')
        wire = io.StringIO()
        with patch.dict(os.environ, {"HERMES_HOME": "/home/reviewer/profile"}), \
             patch.dict(sys.modules, {"run_agent": module}), patch.object(Path, "mkdir"), \
             patch.object(Path, "write_text"), patch("http.server.ThreadingHTTPServer"), \
             patch("threading.Thread"), patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", wire):
            relay = runpy.run_path(RELAY)["Relay"]
            agent.run_conversation.assert_called_once_with("prompt")
            self.assertEqual(json.loads(wire.getvalue()), "advice")
            handler = MagicMock()
            handler.path = "/other"
            relay.do_POST(handler)
            handler.send_error.assert_called_once_with(404)
            handler.path = "/v1/chat/completions"
            handler.headers = {"Content-Length": "2"}
            handler.rfile.read.return_value = b"{}"
            relay.do_POST(handler)
            handler.wfile.write.assert_called_once_with(b"{}\n")
