#!/usr/bin/env python3
"""DEMO agent loop — clearly labelled example, not a real agent.

Runs a fake "tool call" once a second, checking the kill switch before
every step. Stop it any of these ways:

  * touch the STOP file:            echo "$(date -u +%FT%TZ)" > STOP
  * with the daemon running:        curl -X POST http://127.0.0.1:8734/stop
  * from the dashboard:             http://127.0.0.1:8734/  -> STOP button

Usage:
    PYTHONPATH=python python3 examples/demo_agent.py
    # or, with the daemon's state dir:
    KILLSWITCH_FILE=~/.agent-killswitch/STOP PYTHONPATH=python python3 examples/demo_agent.py
    # or poll the daemon over HTTP:
    KILLSWITCH_URL=http://127.0.0.1:8734/status PYTHONPATH=python python3 examples/demo_agent.py
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from agent_killswitch import KillSwitch, KillSwitchStopped  # noqa: E402


def fake_tool_call(step):
    print("  [demo] tool call #%d: pretend-work done" % step, flush=True)


def main():
    ks = KillSwitch()
    print("[demo] agent started. Kill switch file: %s" % ks.file)
    if ks.url:
        print("[demo] also polling: %s" % ks.url)
    print("[demo] press the STOP button / create the STOP file to halt me.")
    step = 0
    try:
        while True:
            step += 1
            ks.guard(fake_tool_call, step)
            time.sleep(1)
    except KillSwitchStopped as exc:
        print("[demo] HALTED by kill switch: %s" % exc.reason)
        return 0
    except KeyboardInterrupt:
        print("[demo] interrupted by user (Ctrl+C)")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
