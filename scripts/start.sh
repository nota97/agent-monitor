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

exec .venv/bin/uvicorn app:app --host 127.0.0.1 --port 18081
