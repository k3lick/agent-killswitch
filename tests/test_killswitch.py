"""Tests for the agent_killswitch library (core).

Run:  PYTHONPATH=python python3 -m unittest discover -s tests -v
"""

import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from agent_killswitch import KillSwitch, KillSwitchStopped, isoformat  # noqa: E402


def fresh_ts(offset=0.0):
    return isoformat(time.time() + offset)


class StubHandler(BaseHTTPRequestHandler):
    body = ""
    status_code = 200

    def do_GET(self):
        data = self.body.encode("utf-8")
        self.send_response(self.status_code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass


class KillSwitchCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.stop_file = self.dir / "STOP"

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, **kw):
        kw.setdefault("file", str(self.stop_file))
        kw.setdefault("env", {})
        return KillSwitch(**kw)

    def write_stop(self, when=None):
        self.stop_file.write_text((when or fresh_ts()) + "\n", encoding="utf-8")

    # -- required: stop file halts a loop within one iteration --------------
    def test_stop_file_halts_loop_within_one_iteration(self):
        ks = self.make()
        steps = []

        def loop():
            for i in range(100):
                ks.check()
                steps.append(i)
                if i == 2:
                    self.write_stop()  # stop lands after step 2
            return steps

        with self.assertRaises(KillSwitchStopped):
            loop()
        # Steps 0,1,2 ran; the very next check (step 3) halted the loop.
        self.assertEqual(steps, [0, 1, 2])

    # -- required: resume clears it ------------------------------------------
    def test_resume_clears_stop(self):
        ks = self.make()
        self.write_stop()
        with self.assertRaises(KillSwitchStopped):
            ks.check()
        self.stop_file.unlink()  # resume = remove the STOP file
        self.assertTrue(ks.check())
        self.assertFalse(ks.status()["stopped"])

    # -- required: stale stop ignored -----------------------------------------
    def test_stale_stop_ignored(self):
        ks = self.make()
        # A stop issued an hour before this process started must not halt it.
        self.write_stop(fresh_ts(-3600))
        self.assertTrue(ks.check())
        self.assertFalse(ks.status()["stopped"])

    def test_stale_stop_by_mtime_ignored(self):
        ks = self.make()
        self.stop_file.write_text("not a timestamp\n", encoding="utf-8")
        old = time.time() - 3600
        import os

        os.utime(self.stop_file, (old, old))
        self.assertTrue(ks.check())

    def test_fresh_stop_by_mtime_halts(self):
        ks = self.make()
        # Small gap: filesystem mtime granularity can otherwise make a file
        # written microseconds after construction look older than started_at.
        time.sleep(0.1)
        self.stop_file.write_text("", encoding="utf-8")  # touch-style, no content
        with self.assertRaises(KillSwitchStopped):
            ks.check()

    # -- required: guard() blocks a wrapped call after stop -------------------
    def test_guard_blocks_after_stop(self):
        ks = self.make()
        calls = []

        def tool(x):
            calls.append(x)
            return x * 2

        self.assertEqual(ks.guard(tool, 21), 42)
        self.write_stop()
        with self.assertRaises(KillSwitchStopped):
            ks.guard(tool, 99)
        self.assertEqual(calls, [21])  # second call never ran

    def test_guard_after_check_raises_when_stop_lands_during_call(self):
        ks = self.make()

        def tool():
            self.write_stop()  # stop arrives mid-call
            return "done"

        with self.assertRaises(KillSwitchStopped):
            ks.guard(tool)

    # -- env var ---------------------------------------------------------------
    def test_env_var_stop(self):
        ks = self.make(env={"KILLSWITCH_STOP": "1"})
        with self.assertRaises(KillSwitchStopped):
            ks.check()
        self.assertEqual(ks.status()["source"], "env")

    def test_env_var_not_truthy(self):
        ks = self.make(env={"KILLSWITCH_STOP": "0"})
        self.assertTrue(ks.check())

    # -- required: HTTP stop works ---------------------------------------------
    def _serve_stub(self, body, status_code=200):
        StubHandler.body = body
        StubHandler.status_code = status_code
        server = HTTPServer(("127.0.0.1", 0), StubHandler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d/stop" % server.server_address[1]

    def test_http_stop_plain_timestamp(self):
        url = self._serve_stub("")
        ks = self.make(url=url, poll_seconds=0)
        StubHandler.body = fresh_ts()  # issued after ks started -> fresh
        with self.assertRaises(KillSwitchStopped):
            ks.check()
        self.assertEqual(ks.status()["source"], "http")

    def test_http_stop_json_status_shape(self):
        import json

        url = self._serve_stub("")
        ks = self.make(url=url, poll_seconds=0)
        StubHandler.body = json.dumps({"stopped": True, "stopped_at": fresh_ts()})
        with self.assertRaises(KillSwitchStopped):
            ks.check()

    def test_http_stale_timestamp_ignored(self):
        url = self._serve_stub(fresh_ts(-3600))
        ks = self.make(url=url, poll_seconds=0)
        self.assertTrue(ks.check())

    def test_http_not_stopped_json(self):
        url = self._serve_stub('{"stopped": false, "stopped_at": null}')
        ks = self.make(url=url, poll_seconds=0)
        self.assertTrue(ks.check())

    def test_http_fail_closed_by_default(self):
        # Nothing listening on this port -> connection refused.
        ks = self.make(url="http://127.0.0.1:1/stop", poll_seconds=0)
        with self.assertRaises(KillSwitchStopped):
            ks.check()

    def test_http_fail_open_when_configured(self):
        ks = self.make(
            url="http://127.0.0.1:1/stop", poll_seconds=0, fail_mode="open"
        )
        self.assertTrue(ks.check())

    def test_http_cache_respects_poll_seconds(self):
        url = self._serve_stub(fresh_ts(-3600))  # stale -> running
        ks = self.make(url=url, poll_seconds=60)
        self.assertTrue(ks.check())
        StubHandler.body = fresh_ts()  # now fresh, but cache should hold
        self.assertTrue(ks.check())
        ks.poll_seconds = 0
        with self.assertRaises(KillSwitchStopped):
            ks.check()


if __name__ == "__main__":
    unittest.main()
