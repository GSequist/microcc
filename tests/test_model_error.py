"""A failed model call: one request per attempt, an event for each, --resume sends it again; an unknown --model is refused."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SRC = str(Path(__file__).resolve().parent.parent / "src")


class Failing(BaseHTTPRequestHandler):
    bodies: list[bytes] = []

    def do_POST(self):
        Failing.bodies.append(self.rfile.read(int(self.headers.get("content-length", 0))))
        self.send_response(500)
        self.send_header("x-request-id", "req_1")
        self.send_header("content-length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


class ModelError(unittest.TestCase):
    def setUp(self):
        Failing.bodies = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Failing)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        home = tempfile.mkdtemp(prefix="mcc_model_error_")
        self.project = os.path.join(home, "proj")
        self.env = {"PATH": os.environ["PATH"], "HOME": home, "PYTHONPATH": SRC, "MICROCC_PROVIDER": "openai",
                    "OPENAI_API_KEY": "x", "OPENAI_BASE_URL": f"http://127.0.0.1:{self.server.server_port}/v1"}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def run_headless(self, *args: str) -> list[dict]:
        out = subprocess.run([sys.executable, "-m", "micro_cc.start_headless_", self.project, "--output-format", "stream-json", *args],
                             env=self.env, capture_output=True, text=True, timeout=90)
        return [json.loads(line) for line in out.stdout.splitlines() if line.startswith("{")]

    def test_one_request_per_attempt_then_resume_sends_the_same_history(self):
        events = self.run_headless("say hi", "--model", "gpt-6.3-astra")
        failed = [e for e in events if e.get("type") == "model_call_failed"]
        self.assertEqual(len(Failing.bodies), 3)
        self.assertEqual([(e["attempt"], e["request_id"]) for e in failed], [(1, "req_1"), (2, "req_1"), (3, "req_1")])
        self.assertEqual(events[-1]["reason"], "model_error")

        events = self.run_headless("--resume", "--model", "gpt-6.3-astra")
        self.assertEqual(events[-1]["reason"], "model_error")
        self.assertEqual(len(Failing.bodies), 6)
        self.assertEqual(json.loads(Failing.bodies[3])["input"], json.loads(Failing.bodies[0])["input"])

    def test_an_unknown_model_is_refused_before_any_request(self):
        events = self.run_headless("say hi", "--model", "gpt-nope")
        self.assertEqual(events[-1]["reason"], "bad_model")
        self.assertEqual(Failing.bodies, [])


if __name__ == "__main__":
    unittest.main()
