#!/usr/bin/env bash
# 由工作台启动脚本 source；只修改当前进程及其子进程的 PATH。
WORKBENCH_NODE_VERSION="$(cat "$(dirname "${BASH_SOURCE[0]}")/../.nvmrc")"
WORKBENCH_NODE_DIR="${NVM_DIR:-$HOME/.nvm}/versions/node/v${WORKBENCH_NODE_VERSION}/bin"
if [ -x "$WORKBENCH_NODE_DIR/node" ]; then
  export PATH="$WORKBENCH_NODE_DIR:$PATH"
fi
if [ "$(node --version 2>/dev/null)" != "v$WORKBENCH_NODE_VERSION" ]; then
  echo "工作台需要 Node $WORKBENCH_NODE_VERSION，请在工作台目录执行 nvm install" >&2
  return 1
fi
unset WORKBENCH_NODE_VERSION WORKBENCH_NODE_DIR
