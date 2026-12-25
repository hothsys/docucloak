#!/usr/bin/env bash
# Start, stop, check DocuCloak.
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Prefer the project venv (org convention, hothsys/.github#57); fall back to the system python.
PYTHON="$APP_DIR/.venv/bin/python"
[[ -x "$PYTHON" ]] || PYTHON="python3"
source "$APP_DIR/app.conf"
APP_TITLE="${APP_TITLE:-$APP_NAME}"
PID_FILE="$APP_DIR/.server.pid"
PORT_FILE="$APP_DIR/.server.port"
CODE_FILE="$APP_DIR/.server.code"   # checksum of the app files the running server was started with
LOG_FILE="$APP_DIR/server.log"
DEFAULT_PORT="${PORT:-5903}"  # PORT comes from app.conf (sourced above)

new_enough_python() {
  "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1
}

require_python() {
  if [[ "$PYTHON" != python3 ]] && ! new_enough_python "$PYTHON"; then
    echo "Ignoring .venv: it is broken or older than Python 3.11. Delete it, or recreate it with a newer Python." >&2
    PYTHON=python3
  fi
  new_enough_python "$PYTHON" && return 0
  echo "$APP_TITLE needs Python 3.11 or newer." >&2
  if [[ "$(uname -s)" == Darwin ]]; then
    echo "Install it from https://www.python.org/downloads/macos/, open a new Terminal window," >&2
    echo "and run $0 start again." >&2
  else
    echo "Install a newer Python, then run $0 start again." >&2
  fi
  return 1
}

running_pid() {
  [[ -f "$PID_FILE" ]] || return 1
  local pid; pid="$(cat "$PID_FILE")"
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then echo "$pid"; return 0; fi
  rm -f "$PID_FILE" "$PORT_FILE" "$CODE_FILE"; return 1
}

port_in_use() {
  python3 -c 'import socket,sys;sys.exit(socket.socket().connect_ex(("127.0.0.1",int(sys.argv[1])))!=0)' "$1"
}

open_browser() {
  if command -v xdg-open >/dev/null 2>&1; then xdg-open "$1" >/dev/null 2>&1 || true; else open "$1" 2>/dev/null || true; fi
}

code_checksum() {
  # Content, not modification time: AirDrop and copies keep the old date.
  # Include the launcher and every backend module, since all are imported at startup.
  python3 - "$APP_DIR" <<'PY' | cksum
import pathlib, sys
root = pathlib.Path(sys.argv[1])
for path in [root / 'app.py', *sorted((root / 'lib').rglob('*.py'))]:
    sys.stdout.buffer.write(path.read_bytes())
PY
}

# On a new Mac this path is only a placeholder until the Command Line Tools are in.
APPLE_PYTHON="${APPLE_PYTHON:-/usr/bin/python3}"
CLT_INSTALLER="Install Command Line Developer Tools"

ensure_command_line_tools() {
  # Only when python3 is Apple's placeholder. A Mac with its own Python, and
  # Linux, never see the installer.
  [[ "$(uname -s)" == Darwin ]] || return 0
  [[ "$(command -v python3 || true)" == "$APPLE_PYTHON" ]] || return 0
  xcode-select -p >/dev/null 2>&1 && return 0

  local rerun="Run xcode-select --install, click Install, then run $0 start again."
  echo "Apple's Command Line Tools are missing. Starting the installer..."
  if ! xcode-select --install && ! pgrep -f "$CLT_INSTALLER" >/dev/null 2>&1; then
    echo "The installer did not start. $rerun" >&2
    return 1
  fi

  local poll="${CLT_POLL_SECONDS:-5}" limit="${CLT_WAIT_SECONDS:-3600}"
  local started=$SECONDS seen=0 gone=0
  echo "Click Install in Apple's dialog (enter your password if asked). Waiting for it to finish..."
  until xcode-select -p >/dev/null 2>&1; do
    if pgrep -f "$CLT_INSTALLER" >/dev/null 2>&1; then
      seen=1 gone=0
    elif (( seen )); then
      gone=$((gone + 1))
    fi
    # The dialog was open and has stayed closed: cancelled.
    if (( gone >= 3 )); then
      echo "The install was closed before it finished. $rerun" >&2
      return 1
    fi
    if (( SECONDS - started >= limit )); then
      echo "Gave up waiting for the Command Line Tools. $rerun" >&2
      return 1
    fi
    sleep "$poll"
  done
  echo "Command Line Tools installed."
}

start() {
  local port="${1:-$DEFAULT_PORT}"
  local pid
  if pid="$(running_pid)"; then
    if [[ "$(cat "$CODE_FILE" 2>/dev/null)" == "$(code_checksum)" ]]; then
      echo "$APP_TITLE running (PID $pid) at http://localhost:$(cat "$PORT_FILE")"; open_browser "http://localhost:$(cat "$PORT_FILE")"; return 0
    fi
    echo "$APP_TITLE was updated since it started; restarting it."
    stop
  fi
  if ! command -v tesseract >/dev/null 2>&1 && [[ ! -x /opt/homebrew/bin/tesseract && ! -x /usr/local/bin/tesseract ]]; then
    echo "Warning: Tesseract not found; scanned PDFs and images can't be redacted (brew install tesseract)." >&2
  fi
  ensure_command_line_tools || return 1
  if port_in_use "$port"; then
    echo "Port $port is already in use by another program. Change PORT in app.conf, or stop that program." >&2
    return 1
  fi
  require_python || return 1
  code_checksum > "$CODE_FILE"
  # Hand the resolved port (argument, else app.conf, else the default) to the backend.
  PORT="$port" nohup "$PYTHON" "$APP_DIR/app.py" >> "$LOG_FILE" 2>&1 &
  pid=$!
  echo "$pid" > "$PID_FILE"
  echo "$port" > "$PORT_FILE"
  # Open the browser only once the server accepts connections: it takes a few
  # seconds to load its libraries, and opening earlier shows "can't be reached"
  local waited=0
  until port_in_use "$port"; do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$PID_FILE" "$PORT_FILE" "$CODE_FILE"
      echo "$APP_TITLE failed to start. See $LOG_FILE for details." >&2
      return 1
    fi
    if (( waited >= 100 )); then  # 20 seconds
      echo "$APP_TITLE is taking a while to start (PID $pid). Open http://localhost:$port in a moment."
      return 0
    fi
    sleep 0.2
    waited=$((waited + 1))
  done
  echo "$APP_TITLE started at http://localhost:$port (PID $pid)"
  open_browser "http://localhost:$port"
}

stop() {
  local pid
  if pid="$(running_pid)"; then kill "$pid" 2>/dev/null || true; sleep 1; fi
  rm -f "$PID_FILE" "$PORT_FILE" "$CODE_FILE"
  echo "$APP_TITLE stopped."
}

status() {
  if pid="$(running_pid)"; then echo "Running PID $pid at http://localhost:$(cat "$PORT_FILE" 2>/dev/null || echo '?')"; else echo "Not running."; fi
}

case "${1:-start}" in
  start) start "${2:-}" ;;
  stop) stop ;;
  restart) stop; sleep 0.5; start "${2:-}" ;;
  status) status ;;
  logs) tail -f "$LOG_FILE" ;;
  *) echo "Usage: $0 {start|stop|restart|status|logs} [port]"; exit 1 ;;
esac
