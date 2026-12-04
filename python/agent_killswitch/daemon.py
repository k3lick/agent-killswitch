"""agent_killswitch daemon — local control server for the kill switch.

Endpoints (default http://127.0.0.1:8734):
    GET  /          web dashboard (Stop / Resume buttons, state, audit log)
    GET  /status    JSON state
    POST /stop      write the STOP file (now) + audit event
    POST /resume    delete the STOP file + audit event
    GET  /audit     JSON audit events, newest first (max 200)
    GET  /healthz   {"status": "ok"} — for install scripts / uptime checks

Remote mode: if KILLSWITCH_REMOTE_URL is set, the daemon polls it every
KILLSWITCH_POLL_SECONDS. If the URL serves a timestamp newer than the last
one acted on (e.g. a GitHub raw file containing an ISO timestamp), the
daemon writes that timestamp into the STOP file and records a "remote_stop"
audit event — so a phone can stop an agent running anywhere. The daemon
never auto-resumes: clearing a stop is always an explicit POST /resume
(or deleting the STOP file by hand).

Configuration (environment; a .env file next to the repo root is loaded
if present, without overriding real environment variables):
    KILLSWITCH_HOST         bind host (default 127.0.0.1 — keep it local!)
    KILLSWITCH_PORT         bind port (default 8734)
    KILLSWITCH_STATE_DIR    state directory (default ~/.agent-killswitch)
    KILLSWITCH_FILE         STOP file path (default <state_dir>/STOP)
    KILLSWITCH_REMOTE_URL   URL to poll for a remote stop timestamp
    KILLSWITCH_POLL_SECONDS remote poll interval (default 5)
    KILLSWITCH_WEB_DIR      dashboard directory (default <repo>/web)

Security note: there is no authentication. The daemon is meant to bind to
localhost only. Binding it to a public interface hands anyone who can reach
it the power to stop (and resume) your agents.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .core import isoformat, parse_timestamp, redact_url

AUDIT_LIMIT = 200

_FALLBACK_DASHBOARD = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>agent-killswitch</title></head><body>
<h1>agent-killswitch</h1>
<p>Dashboard file not found; use the JSON API: GET /status, POST /stop,
POST /resume, GET /audit.</p>
</body></html>
"""


def load_dotenv(path):
    """Tiny .env loader: KEY=VALUE lines, never overrides real env vars."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def default_state_dir(env=None):
    env = os.environ if env is None else env
    return Path(env.get("KILLSWITCH_STATE_DIR") or (Path.home() / ".agent-killswitch"))


def default_web_dir(env=None):
    env = os.environ if env is None else env
    if env.get("KILLSWITCH_WEB_DIR"):
        return Path(env["KILLSWITCH_WEB_DIR"])
    # python/agent_killswitch/daemon.py -> repo root is two parents up.
    return Path(__file__).resolve().parents[2] / "web"


class KillSwitchDaemon:
    """Holds daemon state; create_server() wires it to HTTP."""

    def __init__(self, *, state_dir=None, stop_file=None, web_dir=None,
                 remote_url=None, poll_seconds=None, env=None):
        env = os.environ if env is None else env
        self.started_at = time.time()
        self.state_dir = Path(state_dir) if state_dir else default_state_dir(env)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        if stop_file:
            self.stop_file = Path(stop_file)
        elif env.get("KILLSWITCH_FILE"):
            self.stop_file = Path(env["KILLSWITCH_FILE"])
        else:
            self.stop_file = self.state_dir / "STOP"
        self.audit_file = self.state_dir / "audit.jsonl"
        self.web_dir = Path(web_dir) if web_dir else default_web_dir(env)
        self.remote_url = remote_url if remote_url is not None else (env.get("KILLSWITCH_REMOTE_URL") or None)
        ps = poll_seconds if poll_seconds is not None else env.get("KILLSWITCH_POLL_SECONDS")
        try:
            self.poll_seconds = float(ps) if ps not in (None, "") else 5.0
        except (TypeError, ValueError):
            self.poll_seconds = 5.0
        self._lock = threading.Lock()
        self._last_remote_ts = 0.0
        self._last_polled_at = None
        self._stop_event = threading.Event()
        self._poller = None

    # -- audit --------------------------------------------------------------

    def audit(self, event, source, detail=""):
        entry = {
            "ts": isoformat(time.time()),
            "event": event,
            "source": source,
            "detail": detail,
        }
        with self._lock:
            with open(self.audit_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        return entry

    def read_audit(self, limit=AUDIT_LIMIT):
        events = []
        try:
            with open(self.audit_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        events.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            pass
        events.reverse()  # newest first
        return events[:limit]

    # -- state --------------------------------------------------------------

    def stopped_at(self):
        """Epoch of the current STOP file, or None if no STOP file."""
        if not self.stop_file.exists():
            return None
        ts = None
        try:
            ts = parse_timestamp(self.stop_file.read_text(encoding="utf-8", errors="replace")[:4096])
        except OSError:
            ts = None
        if ts is None:
            try:
                ts = self.stop_file.stat().st_mtime
            except OSError:
                return None
        return ts

    def status(self):
        ts = self.stopped_at()
        return {
            "stopped": ts is not None,
            "stopped_at": isoformat(ts) if ts else None,
            "stop_file": str(self.stop_file),
            "state_dir": str(self.state_dir),
            "daemon_started_at": isoformat(self.started_at),
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "remote": {
                "configured": bool(self.remote_url),
                "url": redact_url(self.remote_url),
                "poll_seconds": self.poll_seconds,
                "last_polled_at": isoformat(self._last_polled_at) if self._last_polled_at else None,
                "last_remote_ts": isoformat(self._last_remote_ts) if self._last_remote_ts else None,
            },
        }

    def stop(self, source="http", detail="", when=None):
        ts = float(when) if when is not None else time.time()
        self.stop_file.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self.stop_file.write_text(isoformat(ts) + "\n", encoding="utf-8")
        self.audit("stop", source, detail)
        return self.status()

    def resume(self, source="http", detail=""):
        with self._lock:
            try:
                self.stop_file.unlink()
            except FileNotFoundError:
                pass
        self.audit("resume", source, detail)
        return self.status()

    # -- remote polling ------------------------------------------------------

    def _poll_once(self):
        self._last_polled_at = time.time()
        req = urllib.request.Request(
            self.remote_url, headers={"User-Agent": "agent-killswitch-daemon/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = resp.read(65536).decode("utf-8", errors="replace")
        except Exception:
            return  # unreachable remote: keep polling, never auto-resume
        text = body.strip()
        ts = None
        if text.upper() == "STOP":
            ts = time.time()
        else:
            ts = parse_timestamp(text)
        if ts is not None and ts > self._last_remote_ts:
            self._last_remote_ts = ts
            self.stop(source="remote", detail="remote stop via %s" % redact_url(self.remote_url), when=ts)

    def _poll_loop(self):
        while not self._stop_event.wait(self.poll_seconds):
            self._poll_once()

    def start_poller(self):
        if self.remote_url and self._poller is None:
            self._poller = threading.Thread(target=self._poll_loop, daemon=True, name="killswitch-remote-poll")
            self._poller.start()

    def shutdown(self):
        self._stop_event.set()


def make_handler(daemon):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "agent-killswitch/1.0"

        # -- helpers ---------------------------------------------------------
        def _send(self, code, body, content_type="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body)
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0:
                return {}
            try:
                raw = self.rfile.read(min(length, 65536))
                data = json.loads(raw.decode("utf-8", errors="replace"))
                return data if isinstance(data, dict) else {}
            except (ValueError, OSError):
                return {}

        def log_message(self, fmt, *args):  # keep stderr quiet; no query strings
            pass

        # -- routes ------------------------------------------------------------
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                index = daemon.web_dir / "index.html"
                try:
                    html = index.read_text(encoding="utf-8")
                except OSError:
                    html = _FALLBACK_DASHBOARD
                self._send(200, html, "text/html; charset=utf-8")
            elif path == "/status":
                self._send(200, daemon.status())
            elif path == "/audit":
                self._send(200, {"events": daemon.read_audit()})
            elif path == "/healthz":
                self._send(200, {"status": "ok"})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path == "/stop":
                body = self._read_json_body()
                source = str(body.get("source") or "http")[:64]
                self._send(200, daemon.stop(source=source, detail="from %s" % self.client_address[0]))
            elif path == "/resume":
                body = self._read_json_body()
                source = str(body.get("source") or "http")[:64]
                self._send(200, daemon.resume(source=source, detail="from %s" % self.client_address[0]))
            else:
                self._send(404, {"error": "not found"})

    return Handler


def create_server(host="127.0.0.1", port=8734, daemon=None):
    daemon = daemon or KillSwitchDaemon()
    server = ThreadingHTTPServer((host, port), make_handler(daemon))
    server.daemon_threads = True
    return server, daemon


def main(argv=None):
    repo_root = Path(__file__).resolve().parents[2]
    load_dotenv(repo_root / ".env")
    host = os.environ.get("KILLSWITCH_HOST") or "127.0.0.1"
    try:
        port = int(os.environ.get("KILLSWITCH_PORT") or 8734)
    except ValueError:
        port = 8734
    server, daemon = create_server(host, port)
    daemon.audit("daemon_start", "daemon", "listening on %s:%d" % (host, port))
    daemon.start_poller()
    print("agent-killswitch daemon on http://%s:%d (state: %s)" % (host, port, daemon.state_dir), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        daemon.shutdown()
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
