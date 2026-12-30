"""Network-disabled Hermes. Only its text request and response cross the container boundary."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if os.environ.get("HERMES_HOME") != "/home/reviewer/profile":
    raise SystemExit("Run the review in the pilot container")
profile = Path(os.environ["HERMES_HOME"])
profile.mkdir(mode=0o700)
(profile / "config.yaml").write_text("model:\n  streaming: false\n", encoding="utf-8")
wire, sys.stdout = sys.stdout, sys.stderr
from run_agent import AIAgent


class Relay(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        print(json.dumps(request), file=wire, flush=True)
        reply = sys.stdin.buffer.readline()
        if not reply:
            os._exit(1)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)


prompt = json.loads(sys.stdin.buffer.readline())
# A model request can spend several minutes waiting for local inference.
# Keep accepting Docker health checks while that request owns the relay.
with ThreadingHTTPServer(("127.0.0.1", 47831), Relay) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    agent = AIAgent(base_url="http://127.0.0.1:47831/v1", api_key="local",
                    provider="custom", model="gyro-gyro-s", enabled_toolsets=[],
                    skip_context_files=True, skip_memory=True, skip_background_review=True,
                    quiet_mode=True, save_trajectories=False)
    if agent.tools:
        raise RuntimeError("The advisory pilot requires a tool-free agent")
    result = agent.run_conversation(prompt)
    if result.get("error") or not result.get("final_response"):
        raise RuntimeError("Hermes returned no advice")
    print(json.dumps(result["final_response"]), file=wire, flush=True)
