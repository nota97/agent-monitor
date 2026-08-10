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
  if [ ! -x .venv/bin/python ]; then
    echo "缺少已安装的运行环境，请先执行 scripts/bootstrap.sh" >&2
    exit 1
  fi
}

is_running() {
  local pid_file="$1"
  [ -f "$pid_file" ] && kill -0 "$(cat "$pid_file")" 2>/dev/null
}

start_backend() {
  load_env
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
  if is_running "$pid_file"; then
    kill "$(cat "$pid_file")"
    echo "$name stopped pid=$(cat "$pid_file")"
  else
    echo "$name 未运行"
  fi
  rm -f "$pid_file"
}

status_one() {
  local name="$1"
  local pid_file="$PID_DIR/$name.pid"
  if is_running "$pid_file"; then
    local pid="$(cat "$pid_file")"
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
    stop_one backend
    ;;
  restart)
    "$0" stop
    "$0" start
    ;;
  status)
    status_one backend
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
