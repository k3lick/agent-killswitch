"""Tests for the agent_killswitch daemon (Python).

Run:  PYTHONPATH=python python3 -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from agent_killswitch.daemon import KillSwitchDaemon, create_server  # noqa: E402
from agent_killswitch import KillSwitch, KillSwitchStopped, isoformat  # noqa: E402
import time  # noqa: E402


def http(method, url, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, resp.read().decode("utf-8")


class DaemonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.daemon = KillSwitchDaemon(state_dir=self.state_dir, env={})
        self.server, _ = create_server("127.0.0.1", 0, daemon=self.daemon)
        self.port = self.server.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.daemon.shutdown()
        self.server.shutdown()
        self.tmp.cleanup()

    def test_status_starts_running(self):
        code, body = http("GET", self.base + "/status")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertFalse(data["stopped"])
        self.assertIsNone(data["stopped_at"])

    def test_stop_then_resume(self):
        code, body = http("POST", self.base + "/stop", {"source": "test"})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["stopped"])
        self.assertTrue(self.daemon.stop_file.exists())

        code, body = http("POST", self.base + "/resume", {"source": "test"})
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(body)["stopped"])
        self.assertFalse(self.daemon.stop_file.exists())

    # -- required: audit log written -------------------------------------------
    def test_audit_log_written(self):
        http("POST", self.base + "/stop", {"source": "test"})
        http("POST", self.base + "/resume", {"source": "test"})
        code, body = http("GET", self.base + "/audit")
        self.assertEqual(code, 200)
        events = json.loads(body)["events"]
        kinds = [e["event"] for e in events]
        self.assertIn("stop", kinds)
        self.assertIn("resume", kinds)
        for e in events:
            self.assertIn("ts", e)
            self.assertIn("source", e)
        # newest first
        self.assertEqual(events[0]["event"], "resume")
        # and the JSONL file exists on disk
        self.assertTrue((self.state_dir / "audit.jsonl").exists())

    def test_dashboard_served(self):
        code, body = http("GET", self.base + "/")
        self.assertEqual(code, 200)
        self.assertIn("agent-killswitch", body)
        self.assertIn("btn-stop", body)

    def test_healthz(self):
        code, body = http("GET", self.base + "/healthz")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["status"], "ok")

    def test_unknown_path_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            http("GET", self.base + "/nope")
        self.assertEqual(ctx.exception.code, 404)

    def test_library_stops_via_daemon_file(self):
        # Agent watching the daemon's STOP file halts after POST /stop.
        ks = KillSwitch(file=str(self.daemon.stop_file), env={})
        self.assertTrue(ks.check())
        http("POST", self.base + "/stop", {})
        with self.assertRaises(KillSwitchStopped):
            ks.check()

    def test_library_stops_via_daemon_status_url(self):
        # Agent polling the daemon's /status over HTTP halts after POST /stop.
        ks = KillSwitch(url=self.base + "/status", poll_seconds=0, env={})
        self.assertTrue(ks.check())
        http("POST", self.base + "/stop", {})
        with self.assertRaises(KillSwitchStopped):
            ks.check()
        http("POST", self.base + "/resume", {})
        self.assertTrue(ks.check())


class RemotePollTests(unittest.TestCase):
    """Daemon remote mode: poll a URL serving a timestamp -> stop."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"

    def tearDown(self):
        self.tmp.cleanup()

    def test_remote_timestamp_triggers_stop(self):
        class H(BaseHTTPRequestHandler):
            body = ""

            def do_GET(self):
                data = self.body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, fmt, *args):
                pass

        H.body = isoformat(time.time())
        stub = HTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=stub.serve_forever, daemon=True)
        t.start()
        self.addCleanup(stub.server_close)
        self.addCleanup(stub.shutdown)
        url = "http://127.0.0.1:%d/STOP" % stub.server_address[1]

        daemon = KillSwitchDaemon(state_dir=self.state_dir, remote_url=url, env={})
        self.assertFalse(daemon.status()["stopped"])
        daemon._poll_once()
        self.assertTrue(daemon.status()["stopped"])
        events = daemon.read_audit()
        self.assertEqual(events[0]["event"], "stop")
        self.assertEqual(events[0]["source"], "remote")

        # A second poll with the same timestamp does not re-audit.
        daemon._poll_once()
        self.assertEqual(len(daemon.read_audit()), 1)

        # Remote file disappearing does NOT auto-resume.
        H.body = ""
        daemon._poll_once()
        self.assertTrue(daemon.status()["stopped"])


if __name__ == "__main__":
    unittest.main()
