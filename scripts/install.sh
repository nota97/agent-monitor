#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p database logs screenshots
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp scripts/com.agent.monitor.plist ~/Library/LaunchAgents/com.agent.monitor.plist
cp scripts/com.agent.monitor.telegram.plist ~/Library/LaunchAgents/com.agent.monitor.telegram.plist
launchctl load ~/Library/LaunchAgents/com.agent.monitor.plist
launchctl load ~/Library/LaunchAgents/com.agent.monitor.telegram.plist
