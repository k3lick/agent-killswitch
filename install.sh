#!/usr/bin/env bash
# agent-killswitch installer / starter for Linux, macOS and Termux (Android).
# Starts the kill switch daemon (Python, stdlib only — no pip packages).
# Usage:
#   bash install.sh              install (if needed) and start in background
#   bash install.sh --start-only just start (skip install checks)
#   bash install.sh --foreground run in the foreground (Ctrl+C to stop)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG_FILE="$ROOT/agent-killswitch.log"
PID_FILE="$ROOT/agent-killswitch.pid"
PORT="${KILLSWITCH_PORT:-8734}"
HOST="${KILLSWITCH_HOST:-127.0.0.1}"

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

is_termux() {
  [ -n "${TERMUX_VERSION:-}" ] || [ -d /data/data/com.termux/files/usr ]
}

find_python() {
  if command -v python3 >/dev/null 2>&1; then
    echo "python3"
  elif command -v python >/dev/null 2>&1; then
    echo "python"
  else
    echo ""
  fi
}

install_python() {
  if is_termux; then
    say "Installing Python via pkg (Termux)..."
    pkg update -y && pkg install -y python
  elif command -v apt-get >/dev/null 2>&1; then
    say "Installing Python via apt-get..."
    sudo apt-get update && sudo apt-get install -y python3
  elif command -v brew >/dev/null 2>&1; then
    say "Installing Python via Homebrew..."
    brew install python3
  else
    die "Python 3 not found and no supported package manager detected. Install Python 3.9+ manually, then re-run."
  fi
}

ensure_env() {
  if [ ! -f "$ROOT/.env" ] && [ -f "$ROOT/.env.example" ]; then
    cp "$ROOT/.env.example" "$ROOT/.env"
    say "Created .env from .env.example (edit it to change port/state dir/etc.)."
  fi
}

is_running() {
  [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null
}

start_background() {
  local py="$1"
  if is_running; then
    say "agent-killswitch daemon is already running (PID $(cat "$PID_FILE"))."
    say "Dashboard: http://$HOST:$PORT/"
    return 0
  fi
  say "Starting agent-killswitch daemon on $HOST:$PORT ..."
  PYTHONPATH="$ROOT/python" nohup "$py" -m agent_killswitch > "$LOG_FILE" 2>&1 &
  echo $! > "$PID_FILE"
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    if command -v curl >/dev/null 2>&1; then
      if curl -fs "http://$HOST:$PORT/healthz" >/dev/null 2>&1; then
        say "Running. Dashboard: http://$HOST:$PORT/"
        say "Stop an agent:  curl -X POST http://$HOST:$PORT/stop"
        say "Stop the daemon: bash stop.sh"
        return 0
      fi
    else
      sleep 1
      if is_running; then
        say "Running (PID $(cat "$PID_FILE")). Dashboard: http://$HOST:$PORT/"
        return 0
      fi
    fi
    sleep 0.5
  done
  die "Daemon did not come up. Check the log: $LOG_FILE"
}

main() {
  local mode="${1:-}"
  local py
  py="$(find_python)"

  if [ "$mode" != "--start-only" ] && [ "$mode" != "--foreground" ]; then
    if [ -z "$py" ]; then
      install_python
      py="$(find_python)"
      [ -n "$py" ] || die "Python installation did not provide python3."
    fi
    say "Using $py ($("$py" --version 2>&1)). No pip packages needed (stdlib only)."
    ensure_env
  fi

  [ -n "$py" ] || die "python3 not found. Run without --start-only to install."

  if [ "$mode" = "--foreground" ]; then
    say "Running daemon in foreground on $HOST:$PORT (Ctrl+C to stop)..."
    PYTHONPATH="$ROOT/python" exec "$py" -m agent_killswitch
  fi

  start_background "$py"
}

main "$@"
