#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
source scripts/node-env.sh

PYTHON_BIN="${PYTHON_BIN:-python3.12}"
"$PYTHON_BIN" -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/pip install -r requirements.lock
