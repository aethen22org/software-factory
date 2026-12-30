"""Test the isolated Hermes review API without running a model."""
import io
import json
import os
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import MagicMock, patch

RELAY = str(Path(__file__).resolve().parents[1] / "src" / "pilot" / "bridge" / "hermes_review.py")


class PilotTests(unittest.TestCase):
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
