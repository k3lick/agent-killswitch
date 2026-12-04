"""agent_killswitch — a kill switch for AI agents.

The pattern (proven live in PR Guardian / SentinAI Guardian): a stop signal
lives outside the agent — a local STOP file, an environment variable, or an
HTTP endpoint — and the agent checks it before every tool call. A stop issued
*before* the agent process started is stale and ignored, so an old STOP file
never blocks a fresh run.

Core API:
    ks = KillSwitch()          # captures process start time
    ks.check()                 # raises KillSwitchStopped if stopped
    ks.guard(fn, *args)        # check() -> fn(...) -> check()
    ks.status()                # dict, never raises

Module-level convenience functions (check / guard / status) use a default
instance created at import time.

Configuration (environment, or constructor arguments which win):
    KILLSWITCH_FILE          STOP file path (default: ./STOP)
    KILLSWITCH_URL           HTTP endpoint to poll for a stop signal
    KILLSWITCH_POLL_SECONDS  HTTP cache window in seconds (default: 5)
    KILLSWITCH_FAIL_MODE     "closed" (default) or "open" — what an HTTP
                             error means when KILLSWITCH_URL is configured.
                             "closed": unreachable URL = stopped (safe).
                             "open":   unreachable URL = keep running.
    KILLSWITCH_STOP          if set to 1/true/yes/on, always stopped.

Safety rules this library follows:
  * It never swallows the stop signal — check() raises, guard() propagates.
  * It never auto-resumes — clearing a stop is an explicit external act
    (delete the file, POST /resume to the daemon, unset the env var).
  * The library itself never writes or deletes the STOP file.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

__all__ = [
    "KillSwitch",
    "KillSwitchStopped",
    "check",
    "guard",
    "status",
    "parse_timestamp",
    "isoformat",
]

_TRUTHY = ("1", "true", "yes", "on")
_UNSET = object()  # sentinel: "HTTP result not fetched yet" (None is a valid result)


class KillSwitchStopped(Exception):
    """Raised by check()/guard() when a fresh stop signal is present."""

    def __init__(self, reason, source=None, stopped_at=None):
        super().__init__(reason)
        self.reason = reason
        self.source = source
        self.stopped_at = stopped_at  # ISO string or None


def parse_timestamp(text):
    """Parse ISO-8601 or epoch-seconds text -> epoch float, or None."""
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def isoformat(epoch):
    """Epoch float -> ISO-8601 UTC string with Z suffix."""
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def redact_url(url):
    """Strip query string / fragment so tokens in URLs never reach logs."""
    if not url:
        return url
    return url.split("?", 1)[0].split("#", 1)[0]


class KillSwitch:
    """One kill switch, bound to one agent process.

    started_at is captured at construction (default: now). A stop signal
    timestamped before started_at is stale and ignored; one timestamped
    at or after started_at is fresh and halts the agent.
    """

    def __init__(
        self,
        *,
        file=None,
        url=None,
        poll_seconds=None,
        fail_mode=None,
        started_at=None,
        env=None,
        http_timeout=5.0,
    ):
        self._env = os.environ if env is None else env
        self.started_at = float(started_at) if started_at is not None else time.time()
        self.file = file if file is not None else (self._env.get("KILLSWITCH_FILE") or "STOP")
        self.url = url if url is not None else (self._env.get("KILLSWITCH_URL") or None)
        ps = poll_seconds if poll_seconds is not None else self._env.get("KILLSWITCH_POLL_SECONDS")
        try:
            self.poll_seconds = float(ps) if ps not in (None, "") else 5.0
        except (TypeError, ValueError):
            self.poll_seconds = 5.0
        fm = fail_mode if fail_mode is not None else (self._env.get("KILLSWITCH_FAIL_MODE") or "closed")
        fm = str(fm).lower()
        self.fail_mode = fm if fm in ("open", "closed") else "closed"
        self.http_timeout = float(http_timeout)
        self._http_cache = (0.0, _UNSET)  # (fetched_at_epoch, result dict, None, or _UNSET)

    # -- individual signal checks (each returns a stop dict or None) -------

    def _check_env(self):
        val = self._env.get("KILLSWITCH_STOP")
        if val is not None and str(val).strip().lower() in _TRUTHY:
            return {
                "source": "env",
                "stopped_at": None,
                "reason": "KILLSWITCH_STOP environment variable is set",
            }
        return None

    def _check_file(self):
        path = self.file
        if not path or not os.path.exists(path):
            return None
        ts = None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                ts = parse_timestamp(f.read(4096))
        except OSError:
            ts = None
        if ts is None:
            try:
                ts = os.path.getmtime(path)
            except OSError:
                return None
        if ts >= self.started_at:
            return {
                "source": "file",
                "stopped_at": isoformat(ts),
                "reason": "STOP file %s (issued %s)" % (path, isoformat(ts)),
            }
        return None  # stale stop: issued before this process started

    def _check_http(self):
        if not self.url:
            return None
        now = time.time()
        fetched_at, cached = self._http_cache
        if cached is not _UNSET and (now - fetched_at) < self.poll_seconds:
            return cached
        result = self._fetch_http()
        self._http_cache = (now, result)
        return result

    def _fetch_http(self):
        req = urllib.request.Request(
            self.url, headers={"User-Agent": "agent-killswitch/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:
                body = resp.read(65536).decode("utf-8", errors="replace")
        except Exception as exc:  # network error, timeout, HTTP error status
            if self.fail_mode == "closed":
                return {
                    "source": "http",
                    "stopped_at": None,
                    "reason": "kill switch URL %s unreachable (%s) — fail-closed"
                    % (redact_url(self.url), type(exc).__name__),
                }
            return None  # fail-open: keep running
        return self._interpret_http_body(body)

    def _interpret_http_body(self, body):
        text = (body or "").strip()
        if not text:
            return None
        # JSON shape (e.g. the daemon's /status): {"stopped": true, "stopped_at": "..."}
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if isinstance(data, dict) and "stopped" in data:
                if not data.get("stopped"):
                    return None
                ts = parse_timestamp(data.get("stopped_at"))
                if ts is None or ts >= self.started_at:
                    return {
                        "source": "http",
                        "stopped_at": isoformat(ts) if ts else None,
                        "reason": "remote stop via %s" % redact_url(self.url),
                    }
                return None  # stale
        # Plain-text shapes: "STOP", or an ISO/epoch timestamp.
        if text.upper() == "STOP":
            return {
                "source": "http",
                "stopped_at": None,
                "reason": "remote STOP via %s" % redact_url(self.url),
            }
        ts = parse_timestamp(text)
        if ts is not None and ts >= self.started_at:
            return {
                "source": "http",
                "stopped_at": isoformat(ts),
                "reason": "remote stop via %s (issued %s)"
                % (redact_url(self.url), isoformat(ts)),
            }
        return None

    # -- public API ---------------------------------------------------------

    def status(self):
        """Return a status dict. Never raises."""
        stop = self._check_env() or self._check_file() or self._check_http()
        base = {
            "started_at": isoformat(self.started_at),
            "checked_at": isoformat(time.time()),
            "file": self.file,
            "url": redact_url(self.url),
            "fail_mode": self.fail_mode,
        }
        if stop:
            base.update(
                {
                    "stopped": True,
                    "source": stop["source"],
                    "stopped_at": stop["stopped_at"],
                    "reason": stop["reason"],
                }
            )
        else:
            base.update(
                {"stopped": False, "source": None, "stopped_at": None, "reason": None}
            )
        return base

    def check(self):
        """Raise KillSwitchStopped if a fresh stop signal exists; else return True."""
        st = self.status()
        if st["stopped"]:
            raise KillSwitchStopped(
                st["reason"], source=st["source"], stopped_at=st["stopped_at"]
            )
        return True

    def guard(self, fn, *args, **kwargs):
        """Run fn(*args, **kwargs) with check() before and after.

        If stopped before: fn never runs. If a stop lands while fn runs,
        the after-check raises and the result is discarded — the call itself
        cannot be un-run, but the agent halts immediately after it.
        """
        self.check()
        result = fn(*args, **kwargs)
        self.check()
        return result

    def wrap(self, fn):
        """Decorator form of guard(): returns a guarded callable."""
        def _wrapped(*args, **kwargs):
            return self.guard(fn, *args, **kwargs)

        _wrapped.__name__ = getattr(fn, "__name__", "wrapped")
        _wrapped.__doc__ = getattr(fn, "__doc__", None)
        return _wrapped


# Default instance, created at import time (started_at = import time).
_default = KillSwitch()


def check():
    """check() on the default instance."""
    return _default.check()


def guard(fn, *args, **kwargs):
    """guard() on the default instance."""
    return _default.guard(fn, *args, **kwargs)


def status():
    """status() on the default instance."""
    return _default.status()
