# Agent Monitor

运行在 Mac 上的个人 Agent Workbench 与 Telegram 命令控制器：用浏览器管理 AI 开发任务，用 Telegram 在不打开电脑时查看任务、处理复核和解除阻塞。

> 定位：轻量级本机 Agent 运维助手，不是 AI 聊天机器人、OpenClaw 或 Agent 编排平台。Telegram 是推荐的远程控制入口；Wechaty 仅作为兼容桥接。

## Workbench：任务派发与人工复核

浏览器打开 `http://127.0.0.1:18081/workbench`，可以按项目管理 Pi 开发任务：

- 添加本地任务或 Redmine 工单编号
- Pi 自动领取队列，同一项目串行执行
- 同一任务第 3 次人工复核驳回后，由 Codex 进行一次只读诊断并将结论交给 Pi；Pi 原有 reviewer 流程不变
- 实时查看任务状态和工具活动
- 权限或信息不足时暂停并等待处理
- 查看完成摘要、嵌套源码仓库的 Git 基线/Diff、当前工作包的改动文件名和执行记录
- 复核驳回后携带反馈继续同一任务
- 复核通过后可选择将 Redmine 工单更新为已解决并登记工时，或仅完成工作台任务并保留工单状态

首版不会自动提交、推送、合并或部署代码。
工作台页面和 API 首版仅允许本机访问；跨设备访问需要后续增加令牌认证。

工作台配置位于 `config.yaml`：

```yaml
workbench:
  enabled: true
  pi_bin: pi
  poll_seconds: 2
  redmine_mcp_command: /path/to/run-redmine-mcp.zsh
  codex_escalation_enabled: true
  codex_escalation_rejection_threshold: 3
  codex_bin: /path/to/codex
  codex_node_bin: /path/to/node/bin
  codex_escalation_timeout_seconds: 300
```

Redmine 凭证由 MCP 服务管理，不保存在工作台数据库中。

首次安装或升级依赖执行 `scripts/bootstrap.sh`；日常 launchd 启动只加载已固定的 `.venv`，不会联网安装依赖。

## Telegram 命令控制

Telegram Bot 是 Workbench 的远程控制面，适合在任务等待复核或阻塞确认时处理：

- `/reviews`：列出待人工复核的任务与完成摘要
- `/review <任务ID>`：查看完成报告、Diff 摘要和改动文件
- `/blocks`：列出等待确认的阻塞项
- `/block <阻塞ID> allow [处理说明]`：允许 Pi 继续执行
- `/block <阻塞ID> reject <原因>`：拒绝当前操作并停止任务
- `状态`、`任务列表`、`截图`、`claude <任务内容>`、`codex <任务内容>`：查看本机状态、任务或派发后台任务

所有 Telegram 命令均受 `allowed_chat_ids` 白名单保护；Workbench 页面和 API 仍只监听本机地址。

## 功能

- 查看 Mac CPU、内存、磁盘、网络、公网 IP
- 监控 Codex Desktop、Claude Code、Cursor、VSCode、Chrome
- 获取桌面截图
- 获取指定应用窗口截图
- 查看 Claude/Codex 最近日志
- 判断 Claude 是否疑似卡住
- 通过微信派发 Claude 简单任务
- 查询任务列表
- 任务完成后主动推送微信通知
- 白名单控制与命令审计

## 架构

```text
个人微信
  ↓
Wechaty
  ↓
Agent Monitor FastAPI
  ↓
Mac Mini

Mac Mini
├── Codex Desktop
├── Claude Code
├── Cursor
├── Chrome
├── VSCode
└── Agent Monitor
```

## 技术栈

- Python 3.12+
- FastAPI
- Pydantic
- SQLite
- SQLAlchemy
- Wechaty
- psutil
- loguru
- yaml
- osascript
- screencapture
- launchd

## 目录结构

```text
agent-monitor/
├── app.py
├── config.yaml
├── requirements.txt
├── README.md
├── PRD.md
├── api
│   ├── wechat.py
│   ├── status.py
│   ├── screenshot.py
│   └── task.py
├── services
│   ├── monitor_service.py
│   ├── screenshot_service.py
│   ├── process_service.py
│   ├── task_service.py
│   └── log_service.py
├── providers
│   └── wechaty_provider.py
├── models
│   ├── task.py
│   └── audit.py
├── database
│   └── sqlite.db
├── logs
│   ├── app.log
│   ├── claude.log
│   └── codex.log
├── screenshots
├── tests
└── scripts
```

## 微信命令

| 命令 | 说明 |
| --- | --- |
| 状态 | 查看 Mac 与 Agent 总体状态 |
| 截图 | 获取当前桌面截图 |
| codex | 查看 Codex 状态 |
| claude | 查看 Claude 状态 |
| cursor | 查看 Cursor 状态 |
| chrome | 查看 Chrome 状态 |
| claude日志 | 查看 Claude 最近 100 行日志 |
| codex日志 | 查看 Codex 最近 100 行日志 |
| codex截图 | 获取 Codex 窗口截图 |
| claude截图 | 获取 Claude 窗口截图 |
| cursor截图 | 获取 Cursor 窗口截图 |
| chrome截图 | 获取 Chrome 窗口截图 |
| claude <任务内容> | 派发 Claude 后台任务 |
| codex <任务内容> | 派发 Codex 后台任务 |
| 任务列表 | 查询最近任务 |
| 帮助 | 返回命令列表 |
| 唤醒 | 唤醒屏幕 |
| 息屏 | 关闭显示器 |

## 返回示例

### 状态

```text
Mac Mini

CPU: 18%
Memory: 13GB / 32GB
Disk: 45%
Network: Online
Public IP: 1.2.3.4

Agent:
🟢 Codex Desktop
🟢 Claude Code
⚪ Cursor
⚪ VSCode
🟢 Chrome
```

### Agent 状态

```json
{
  "codex": {
    "running": true,
    "pid": 1234,
    "cpu": 8.2,
    "memory": 512,
    "started_at": "2026-06-18T08:30:00+08:00",
    "uptime_seconds": 3600
  }
}
```

### 任务提交

```text
任务已提交

任务ID：
202606180001
```

## 配置

`config.yaml`：

```yaml
app:
  host: 127.0.0.1
  port: 18081
  timezone: Asia/Shanghai

wechat:
  enabled: true
  whitelist:
    - wxid_xxx
  allow_file_helper: true

screenshot:
  path: ./screenshots
  retention_days: 7

agent:
  codex:
    display_name: Codex Desktop
    process_name: Codex
    log_path: ./logs/codex.log
  claude:
    display_name: Claude Code
    process_name: claude
    log_path: ./logs/claude.log
    stuck_threshold_minutes: 5
  cursor:
    display_name: Cursor
    process_name: Cursor
  vscode:
    display_name: VSCode
    process_name: Code
  chrome:
    display_name: Chrome
    process_name: Google Chrome

security:
  forbidden_keywords:
    - rm -rf
    - shutdown
    - reboot
    - sudo
```

## API

### 状态

```http
GET /api/status
GET /api/status/agents
GET /api/status/agents/{agent_name}
```

### 截图

```http
POST /api/screenshot/desktop
POST /api/screenshot/window/{agent_name}
```

### 日志

```http
GET /api/logs/{agent_name}?lines=100
GET /api/logs/{agent_name}/health
```

### 微信

```http
POST /api/wechat/command
POST /api/wechat/push
```

## 安全

### 白名单

仅允许配置内的微信 ID 使用：

```yaml
wechat:
  whitelist:
    - wxid_xxx
```

### 禁止危险命令

禁止执行包含以下关键词的任务：

- `rm -rf`
- `shutdown`
- `reboot`
- `sudo`
- `launchctl`
- `chmod 777`
- `mkfs`
- `dd if=`

任务派发只允许固定格式：

```bash
claude -p "<任务内容>"
```

不得直接执行用户输入的 Shell。

### 命令审计

所有微信命令记录到 SQLite：

- 时间
- 微信用户
- 命令
- 执行结果
- 是否成功
- 错误摘要

## 安装

### 1. 安装或升级依赖

```bash
cd /path/to/agent-monitor
scripts/bootstrap.sh
```

### 2. 初始化目录

```bash
mkdir -p database logs screenshots scripts
```

### 3. 启动服务

```bash
uvicorn app:app --host 127.0.0.1 --port 18081
```

### 4. 验证

```bash
curl http://127.0.0.1:18081/api/status
```

## 一键启动

`scripts/start.sh`：

```bash
#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
exec .venv/bin/uvicorn app:app --host 127.0.0.1 --port 18081
```

执行：

```bash
chmod +x scripts/start.sh
./scripts/bootstrap.sh
./scripts/start.sh
```

## Telegram Bot 配置

推荐入口。Telegram Bot 不依赖 Web 微信，稳定性比 Wechaty 更好。

### 1. 创建 Bot

在 Telegram 搜索 `@BotFather`，发送：

```text
/newbot
```

按提示创建后拿到 Bot Token。

### 2. 配置 Token

复制环境变量文件：

```bash
cp .env.example .env
```

编辑 `.env`：

```bash
TELEGRAM_BOT_TOKEN=你的token
```

或写入 `config.yaml`：

```yaml
telegram:
  enabled: true
  bot_token: 你的token
  allowed_chat_ids: []
```

### 3. 获取 chat_id

启动后端：

```bash
./scripts/start.sh
```

另开终端启动 Telegram：

```bash
./scripts/start_telegram.sh
```

给 Bot 发送：

```text
/id
```

Bot 会返回：

```text
chat_id: 123456789
```

将它加入 `config.yaml`：

```yaml
telegram:
  enabled: true
  bot_token: 你的token
  allowed_chat_ids:
    - "123456789"
```

重启 `./scripts/start_telegram.sh`。

### 4. 使用命令

直接给 Bot 发：

```text
帮助
状态
截图
claude日志
codex日志
任务列表
claude 分析订单模块
/reviews
/review <任务ID>
/blocks
/block <阻塞ID> allow 已确认
/block <阻塞ID> reject 不允许修改该配置
```

## Wechaty Bridge

Node Wechaty 负责微信消息监听和主动推送桥接。

```bash
npm install
npm run wechaty
```

或使用脚本：

```bash
./scripts/start_wechaty.sh
```

消息流：

```text
微信消息 -> providers/wechaty_provider.js -> POST /api/wechat/command -> 回复文本或图片
任务完成 -> POST http://127.0.0.1:18080/push -> Wechaty 主动推送
```

需要先在 `config.yaml` 配置 `wechat.whitelist`，可填 `contact.id`，也可临时填终端打印出的 `contact.name()`。推荐最终使用稳定的 `wxid_xxx`。

如果扫码后出现 `wechat4u` / `AssertionError 1 == 0`，表示当前微信账号不支持 Web WeChat 登录。可选方案：

1. 换一个允许 Web 微信登录的微信号。
2. 使用 Wechaty Puppet Service token：

```bash
export WECHATY_PUPPET_SERVICE_TOKEN=你的token
./scripts/start_wechaty.sh
```

3. 暂时用 API 直接测试后端：

```bash
curl -X POST http://127.0.0.1:18081/api/wechat/command \
  -H 'Content-Type: application/json' \
  -d '{"user_id":"Lanlanlan_i99","command":"帮助"}'
```


## 开机自启动

生成 `scripts/com.agent.monitor.plist`：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.agent.monitor</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>/path/to/agent-monitor/scripts/start.sh</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/path/to/agent-monitor</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/path/to/agent-monitor/logs/launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>/path/to/agent-monitor/logs/launchd.err.log</string>
</dict>
</plist>
```

安装：

```bash
cp scripts/com.agent.monitor.plist ~/Library/LaunchAgents/com.agent.monitor.plist
launchctl load ~/Library/LaunchAgents/com.agent.monitor.plist
```

卸载：

```bash
launchctl unload ~/Library/LaunchAgents/com.agent.monitor.plist
rm ~/Library/LaunchAgents/com.agent.monitor.plist
```

## 测试

```bash
pytest
```

核心测试范围：

- 命令解析
- 白名单校验
- 危险命令过滤
- Agent 进程识别
- Claude 卡住判断
- 任务状态流转

## 开发原则

- 代码模块化
- 类型注解完整
- 日志完善
- 异常处理明确
- 最小功能优先
- 支持后续插件化扩展
- 优先兼容 macOS Sonoma / Sequoia

## Codex 连续会话

`codex <任务内容>` 默认使用 Telegram requester 专属的 Codex 会话上下文。

| 命令 | 说明 |
| --- | --- |
| `codex 审查当前项目` | 第一次新建 Codex 会话，后续自动续接 |
| `/codex session` | 查看当前绑定的 Codex session id |
| `/codex new` | 重置上下文，下一次 `codex` 新建会话 |
| `/codex resume <session_id>` | 手动绑定已有 Codex 会话 |

Claude 和 Codex 互不抢 active agent，可并行：

```text
claude 总结需求
codex 审查代码
/ps
```

## cc-connect Inspired Enhancements

参考 cc-connect 的远程 Agent 控制思路，已增加以下增强命令：

| 命令 | 说明 |
| --- | --- |
| `/help` | 查看帮助 |
| `/status` | 查看系统状态 |
| `/tasks` | 查看任务列表 |
| `/ps` | 查看当前工作目录和运行中任务 |
| `/dir` | 查看后台 Claude 工作目录 |
| `/dir /path/to/project` | 设置后台 Claude 执行目录 |
| `/dir reset` | 重置为默认执行目录 |
| `/cancel` | 取消最近一个运行中任务 |
| `/cancel <任务ID>` | 取消指定任务 |
| `/screenshot` | 获取截图 |
| `/wake` | 唤醒屏幕 |
| `/sleep-display` | 息屏 |

`claude <任务内容>` 会在后台执行 `claude -p`；`codex <任务内容>` 会在后台执行 `codex exec`。两者可以并行运行，并使用 `/dir` 设置的目录作为 cwd。

## 后续扩展

- RustDesk 状态监控
- Docker 容器监控
- PostgreSQL 监控
- Git 仓库状态
- Cursor Agent 监控
- Gemini CLI 监控
- GitHub Actions 监控
- MCP 服务监控
- Home Assistant 集成
