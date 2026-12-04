#!/usr/bin/env bash
# Stop the agent-killswitch daemon started by install.sh.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$ROOT/agent-killswitch.pid"

if [ -f "$PID_FILE" ]; then
  PID="$(cat "$PID_FILE")"
  if kill -0 "$PID" 2>/dev/null; then
    kill "$PID"
    echo "Stopped agent-killswitch daemon (PID $PID)."
  else
    echo "PID file exists but process $PID is not running."
  fi
  rm -f "$PID_FILE"
else
  echo "No PID file found — daemon does not appear to be running."
fi
