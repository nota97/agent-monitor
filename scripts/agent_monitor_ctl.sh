#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PID_DIR="$ROOT/.pids"
LOG_DIR="$ROOT/logs"
mkdir -p "$PID_DIR" "$LOG_DIR"

load_env() {
  cd "$ROOT"
  if [ -f .env ]; then
    set -a
    source .env
    set +a
  fi
  export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
  source "$ROOT/scripts/node-env.sh"
  if [ ! -x .venv/bin/python ]; then
    echo "缺少已安装的运行环境，请先执行 scripts/bootstrap.sh" >&2
    exit 1
  fi
}

is_running() {
  local pid_file="$1"
  local pid=""
  local state=""
  [ -f "$pid_file" ] || return 1
  pid="$(cat "$pid_file")"
  kill -0 "$pid" 2>/dev/null || return 1
  state="$(ps -p "$pid" -o stat= 2>/dev/null | tr -d ' ')"
  [ -n "$state" ] && [[ "$state" != Z* ]]
}

backend_listener_pid() {
  lsof -tiTCP:18081 -sTCP:LISTEN 2>/dev/null | head -n 1
}

telegram_process_pid() {
  pgrep -f 'providers/telegram_provider\.py' | head -n 1 || true
}

start_backend() {
  load_env
  if ! is_running "$PID_DIR/runner.pid"; then
    nohup env AGENT_MONITOR_PROCESS_ROLE=runner PYTHONPATH=. "$ROOT/.venv/bin/python" "$ROOT/scripts/runner.py" >> "$LOG_DIR/runner.out.log" 2>> "$LOG_DIR/runner.err.log" &
    echo $! > "$PID_DIR/runner.pid"
    echo "runner started pid=$!"
  fi
  local listener_pid="$(backend_listener_pid)"
  if [ -n "$listener_pid" ]; then
    echo "$listener_pid" > "$PID_DIR/backend.pid"
    echo "backend 已运行 pid=$listener_pid"
    return
  fi
  if is_running "$PID_DIR/backend.pid"; then
    echo "backend 已运行 pid=$(cat "$PID_DIR/backend.pid")"
    return
  fi
  nohup "$ROOT/.venv/bin/uvicorn" app:app --host 127.0.0.1 --port 18081 >> "$LOG_DIR/backend.out.log" 2>> "$LOG_DIR/backend.err.log" &
  echo $! > "$PID_DIR/backend.pid"
  echo "backend started pid=$!"
}

start_telegram() {
  load_env
  local process_pid="$(telegram_process_pid)"
  if [ -n "$process_pid" ]; then
    echo "$process_pid" > "$PID_DIR/telegram.pid"
    echo "telegram 已运行 pid=$process_pid"
    return
  fi
  if is_running "$PID_DIR/telegram.pid"; then
    echo "telegram 已运行 pid=$(cat "$PID_DIR/telegram.pid")"
    return
  fi
  nohup env PYTHONPATH=. "$ROOT/.venv/bin/python" providers/telegram_provider.py >> "$LOG_DIR/telegram.out.log" 2>> "$LOG_DIR/telegram.err.log" &
  echo $! > "$PID_DIR/telegram.pid"
  echo "telegram started pid=$!"
}

stop_one() {
  local name="$1"
  local pid_file="$PID_DIR/$name.pid"
  local pid=""
  if [ "$name" = "backend" ]; then
    pid="$(backend_listener_pid)"
  elif [ "$name" = "telegram" ]; then
    pid="$(telegram_process_pid)"
  fi
  if [ -z "$pid" ] && is_running "$pid_file"; then
    pid="$(cat "$pid_file")"
  fi
  if [ -n "$pid" ]; then
    kill "$pid"
    echo "$name stopped pid=$pid"
  else
    echo "$name 未运行"
  fi
  rm -f "$pid_file"
}

status_one() {
  local name="$1"
  local pid_file="$PID_DIR/$name.pid"
  local pid=""
  if [ "$name" = "backend" ]; then
    pid="$(backend_listener_pid)"
  elif [ "$name" = "telegram" ]; then
    pid="$(telegram_process_pid)"
  fi
  if [ -z "$pid" ] && is_running "$pid_file"; then
    pid="$(cat "$pid_file")"
  fi
  if [ -n "$pid" ]; then
    ps -p "$pid" -o pid,%cpu,%mem,rss,etime,command
  else
    echo "$name 未运行"
  fi
}

case "${1:-status}" in
  start)
    start_backend
    start_telegram
    ;;
  stop)
    stop_one telegram
    stop_one runner
    stop_one backend
    ;;
  restart)
    "$0" stop
    "$0" start
    ;;
  status)
    status_one backend
    status_one runner
    status_one telegram
    ;;
  logs)
    tail -f "$LOG_DIR/backend.out.log" "$LOG_DIR/backend.err.log" "$LOG_DIR/telegram.out.log" "$LOG_DIR/telegram.err.log"
    ;;
  *)
    echo "用法: $0 {start|stop|restart|status|logs}"
    exit 1
    ;;
esac
