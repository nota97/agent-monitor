#!/usr/bin/env bash
set -euo pipefail

if [ $# -eq 0 ]; then
  echo '用法: ./scripts/send_command.sh 状态'
  exit 1
fi

USER_ID="${AGENT_MONITOR_USER_ID:-Lanlanlan_i99}"
COMMAND="$*"
URL="${AGENT_MONITOR_API:-http://127.0.0.1:18081}/api/wechat/command"

python3 - "$URL" "$USER_ID" "$COMMAND" <<'PY'
import json
import sys
import urllib.request

url, user_id, command = sys.argv[1:4]
payload = json.dumps({"user_id": user_id, "command": command}).encode("utf-8")
request = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(request, timeout=30) as response:
    data = json.loads(response.read().decode("utf-8"))

if data.get("type") == "image":
    print(data.get("content", "图片"))
    print(data.get("path", ""))
else:
    print(data.get("content", data))
PY
