#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [ -f .env ]; then
  set -a
  source .env
  set +a
fi

export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

if [ ! -d .venv ]; then
  python3.12 -m venv .venv
fi

source .venv/bin/activate
pip install -r requirements.txt
PYTHONPATH=. python providers/telegram_provider.py
