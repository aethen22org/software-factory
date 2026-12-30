"""Hermes pilot protocol tests. No daemon or inference required."""
import hashlib
import importlib.util
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

script = Path(__file__).resolve().parents[1] / "scripts" / "hermes-pilot.py"
spec = importlib.util.spec_from_file_location("pilot", script)
pilot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)

REQUEST = {"model": pilot.MODEL, "messages": [{"role": "user", "content": "Review diff"}]}
ANSWER = {"model": pilot.MODEL, "object": "chat.completion", "id": "test", "created": 123,
          "choices": [{"index": 0, "finish_reason": "stop",
                       "message": {"role": "assistant", "content": "Check arithmetic."}}]}


def event(content="", reason=None, model=pilot.MODEL, **extras):
    row = {"model": model, "id": "test", "created": 123,
           "choices": [{"delta": {"content": content, **extras}, "finish_reason": reason}]}
    return b"data: " + json.dumps(row).encode() + b"\n"


DONE = b"data: [DONE]\n"


class PilotTest(unittest.TestCase):
    @patch.object(pilot.sys, "argv", ["hermes-pilot.py", "--check"])
    @patch.object(pilot.sys, "stdout", new_callable=io.StringIO)
    @patch.object(pilot.subprocess, "check_output", return_value="sha256:example")
    @patch.object(pilot, "strata")
    def test_preflight_has_no_inference(self, send, build, output):
        send.return_value = {"data": []}
        with self.assertRaises(RuntimeError):
            pilot.main()
        build.assert_not_called()
        send.reset_mock()
        send.return_value = {"data": [{"id": pilot.MODEL}]}
        pilot.main()
        send.assert_called_once_with()
        self.assertIn("sha256:example", output.getvalue())

    @patch.object(pilot.http.client, "HTTPConnection")
    def test_only_local_text_request(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.__iter__.return_value = [b": keepalive\n", event("Check "), event("arithmetic."),
                                          event(reason="stop"), DONE]
        self.assertEqual(pilot.complete(dict(REQUEST, url="https://invalid", max_tokens=9000)), ANSWER)
        connection.assert_called_once_with("127.0.0.1", 47831)
        method, path, body, headers = connection.return_value.request.call_args.args
        self.assertEqual((method, path), ("POST", "/v1/chat/completions"))
        self.assertEqual(json.loads(body), dict(REQUEST, stream=True, max_tokens=512, reasoning_effort="none"))
        self.assertEqual(headers, {"Content-Type": "application/json", "Accept": "text/event-stream"})
        response.status = 307
        with self.assertRaisesRegex(RuntimeError, r"^Local Strata returned HTTP 307$"):
            pilot.strata()

    @patch.object(pilot, "strata")
    def test_no_tool_requests_or_fallback(self, send):
        for extra in ({"tools": [{}]}, {"stream": True}, {"model": "other"},
                      {"messages": [{"role": "tool", "content": "worker"}]}):
            with self.assertRaises(ValueError):
                pilot.complete(dict(REQUEST, **extra))
        send.assert_not_called()

    def test_partial_or_unsafe_stream_cannot_yield_advice(self):
        for rows in ([], [DONE], [event(reason="stop"), DONE], [event("partial"), DONE],
                     [event("partial", "stop")], [event("truncated", "length"), DONE],
                     [event("other", "stop", model="cloud"), DONE],
                     [event("partial"), b'data: {"error":"interrupted"}\n', DONE],
                     [event("bad", "stop", tool_calls=[{}]), DONE],
                     [event("bad", "stop", refusal="declined"), DONE]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                pilot.streamed_reply(rows)

    @patch.object(pilot.subprocess, "Popen")
    @patch.object(pilot, "strata", return_value=ANSWER)
    def test_review_is_ephemeral_and_advisory(self, send, popen):
        proc = popen.return_value.__enter__.return_value
        proc.stdout = io.BytesIO(json.dumps(REQUEST).encode() + b"\n")
        proc.stdin = io.BytesIO()
        proc.communicate.return_value = (b'"Check arithmetic."', None)
        proc.returncode = 0
        diff = b'+ $(false)\n+ ::warning::Untrusted code'
        report = pilot.review("sha256:example", diff)
        self.assertEqual(report, {"advisory": True, "diff_sha256": hashlib.sha256(diff).hexdigest(),
                                  "model": pilot.MODEL, "recommendations": "Check arithmetic."})
        command = popen.call_args.args[0]
        for flag in ("--rm", "--network=none", "--log-driver=none", "--read-only", "--cap-drop=ALL"):
            self.assertIn(flag, command)
        for flag in ("--env", "--mount", "-v", "-e", "--privileged"):
            self.assertNotIn(flag, command)
        self.assertNotIn("$(false)", " ".join(command))
        self.assertIn(diff.decode(), json.loads(proc.stdin.getvalue()))
        send.assert_called_once()

        proc.stdout.seek(0)
        proc.returncode = 1
        proc.communicate.return_value = (b"private error details", None)
        with self.assertRaisesRegex(RuntimeError, r"^Isolated Hermes exited with status 1$"):
            pilot.review("sha256:example", diff)

    @patch.object(pilot.subprocess, "Popen")
    def test_bad_diff_prevents_start(self, popen):
        for value in (b"", b" ", b"x" * (pilot.MAX_DIFF + 1), b"\xff", b"\x00"):
            with self.assertRaises(ValueError):
                pilot.review("image", value)
        popen.assert_not_called()
