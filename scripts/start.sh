#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [ -f .env ]; then
  set -a
  source .env
  set +a
fi

export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
source scripts/node-env.sh

mkdir -p database logs screenshots

if [ ! -x .venv/bin/uvicorn ]; then
  echo "缺少已安装的运行环境，请先执行 scripts/bootstrap.sh" >&2
  exit 1
fi

# A manually started backend may already own the port while launchd is reloading.
# Wait for it instead of starting uvicorn, whose lifespan would otherwise recover tasks.
listener_pid="$(lsof -tiTCP:18081 -sTCP:LISTEN 2>/dev/null | head -n 1 || true)"
if [ -n "$listener_pid" ]; then
  echo "backend 已运行 pid=$listener_pid，等待其退出后接管"
  while lsof -tiTCP:18081 -sTCP:LISTEN >/dev/null 2>&1; do
    sleep 5
  done
fi

runner_pid_file=".pids/runner.pid"
runner_started=0
if [ -f "$runner_pid_file" ] && kill -0 "$(cat "$runner_pid_file")" 2>/dev/null; then
  echo "runner 已运行 pid=$(cat "$runner_pid_file")"
else
  env AGENT_MONITOR_PROCESS_ROLE=runner PYTHONPATH=. .venv/bin/python scripts/runner.py >> logs/runner.out.log 2>> logs/runner.err.log &
  echo $! > "$runner_pid_file"
  runner_started=1
fi

trap 'if [ "$runner_started" = "1" ] && [ -f "$runner_pid_file" ]; then kill "$(cat "$runner_pid_file")" 2>/dev/null || true; rm -f "$runner_pid_file"; fi' EXIT INT TERM
exec .venv/bin/uvicorn app:app --host 127.0.0.1 --port 18081
