#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [ -f .env ]; then
  set -a
  source .env
  set +a
fi

export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

mkdir -p database logs screenshots

if [ ! -x .venv/bin/uvicorn ]; then
  echo "缺少已安装的运行环境，请先执行 scripts/bootstrap.sh" >&2
  exit 1
fi

exec .venv/bin/uvicorn app:app --host 127.0.0.1 --port 18081
