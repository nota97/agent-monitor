#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p database logs screenshots
scripts/bootstrap.sh
project_dir="$(pwd -P)"
launch_agents_dir="$HOME/Library/LaunchAgents"
mkdir -p "$launch_agents_dir"

for plist in com.agent.monitor.plist com.agent.monitor.runner.plist com.agent.monitor.telegram.plist; do
  sed "s|__AGENT_MONITOR_DIR__|$project_dir|g" "scripts/$plist" > "$launch_agents_dir/$plist"
done

launchctl load "$launch_agents_dir/com.agent.monitor.plist"
launchctl load "$launch_agents_dir/com.agent.monitor.runner.plist"
launchctl load "$launch_agents_dir/com.agent.monitor.telegram.plist"
