#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p database logs screenshots
scripts/bootstrap.sh
cp scripts/com.agent.monitor.plist ~/Library/LaunchAgents/com.agent.monitor.plist
cp scripts/com.agent.monitor.telegram.plist ~/Library/LaunchAgents/com.agent.monitor.telegram.plist
launchctl load ~/Library/LaunchAgents/com.agent.monitor.plist
launchctl load ~/Library/LaunchAgents/com.agent.monitor.telegram.plist
