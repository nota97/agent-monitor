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

if [ ! -x .venv/bin/python ]; then
  echo "缺少已安装的运行环境，请先执行 scripts/bootstrap.sh" >&2
  exit 1
fi

exec env PYTHONPATH=. .venv/bin/python providers/telegram_provider.py
