# WeChat Agent Monitor PRD

## 1. 项目概述

WeChat Agent Monitor 是一个运行在 Mac Mini 上的个人 Agent 监控系统。用户通过个人微信发送指令，即可查看和管理本机运行的 AI Agent。

系统定位：

- 不是 AI 聊天机器人
- 不是 OpenClaw
- 不是 Agent 编排平台
- 是专门用于查看和管理本机 Agent 运行状态的轻量级运维助手

## 2. 目标与范围

### 2.1 项目目标

- 通过微信远程查看 Mac Mini 系统状态
- 查看 Codex Desktop、Claude Code、Cursor、VSCode、Chrome 等 Agent/应用状态
- 获取桌面截图或指定应用窗口截图
- 查看 Agent 日志并判断是否疑似卡住
- 通过微信派发简单 Claude 任务
- 查询任务列表与任务状态
- 任务完成后主动推送微信通知
- 记录所有微信命令审计日志

### 2.2 非目标

- 不实现通用 AI 对话能力
- 不实现多 Agent 编排
- 不实现复杂权限系统
- 不执行任意 Shell 命令
- 不替代现有 IDE、Claude Code、Codex Desktop、Cursor

## 3. 用户与使用场景

### 3.1 目标用户

- Mac Mini 个人服务器使用者
- 本机长期运行 Codex Desktop、Claude Code、Cursor 等 AI Agent 的开发者
- 需要通过微信快速查看 Agent 运行情况的人

### 3.2 典型场景

- 外出时查看 Mac Mini 是否正常运行
- 查看 Claude/Codex 是否仍在输出日志
- 远程获取当前桌面或目标应用截图
- 远程发起简单 Claude 分析任务
- 任务完成后收到微信通知

## 4. 整体架构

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

### 4.1 架构说明

- Wechaty 负责微信消息监听、命令解析、图片回复和主动推送
- FastAPI 提供本机监控、截图、日志、任务和审计 API
- SQLite 存储任务记录和审计日志
- psutil/subprocess/osascript/screencapture 获取系统与应用状态
- launchd 负责开机自启动

## 5. 技术栈

### 5.1 后端

- Python 3.12+
- FastAPI
- Pydantic
- SQLite
- SQLAlchemy

### 5.2 微信

- Wechaty

### 5.3 系统监控

- psutil
- subprocess
- osascript
- screencapture

### 5.4 日志

- loguru

### 5.5 配置

- yaml

### 5.6 部署

- launchd
- uvicorn

## 6. 项目目录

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
│   ├── test_command_parser.py
│   ├── test_monitor_service.py
│   ├── test_task_service.py
│   └── test_security.py
└── scripts
    ├── start.sh
    ├── install.sh
    └── com.agent.monitor.plist
```

## 7. 核心功能需求

## 7.1 Agent 状态监控

### 需求描述

监控以下应用：

- Codex Desktop
- Claude Code
- Cursor
- VSCode
- Chrome

### 返回字段

- 是否运行
- PID
- CPU 占用
- 内存占用 MB
- 启动时间
- 运行时长

### 示例返回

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

### 验收标准

- 应用运行时能返回 PID、CPU、内存、启动时间和运行时长
- 应用未运行时返回 `running=false`
- 支持通过 `config.yaml` 配置进程名

## 7.2 Mac 系统状态

### 需求描述

获取 Mac Mini 当前系统状态。

### 状态项

- CPU 使用率
- 内存使用率
- 磁盘使用率
- 电池状态，MacBook 才返回
- 网络状态
- 当前公网 IP
- Agent 状态摘要

### 微信命令

```text
状态
```

### 微信返回示例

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

### 验收标准

- 返回文本适合微信直接阅读
- 网络异常时不影响 CPU、内存、磁盘状态返回
- 公网 IP 获取失败时显示 `Unavailable`

## 7.3 桌面截图

### 需求描述

执行系统截图命令，返回当前桌面截图。

### 实现方式

```bash
screencapture -x screenshot.png
```

### 微信命令

```text
截图
```

### 验收标准

- 生成截图文件到 `screenshots/`
- 微信回复图片消息
- 文件名包含时间戳

## 7.4 应用窗口截图

### 需求描述

仅截取目标应用窗口，避免暴露整个桌面。

### 支持命令

- codex截图
- claude截图
- cursor截图
- chrome截图

### 实现方式

- 使用 AppleScript 获取目标应用窗口位置
- 使用 `screencapture -R x,y,w,h` 裁剪截图
- 将截图保存到 `screenshots/`

### 验收标准

- 只返回目标窗口区域
- 找不到窗口时返回明确错误
- 不 fallback 到整屏截图，避免隐私泄露

## 7.5 Agent 日志查看

### 需求描述

支持查看 Claude 和 Codex 最近日志。

### 支持命令

- claude日志
- codex日志

### 返回内容

- 最近 100 行日志
- 若日志超过微信文本限制，优先返回尾部摘要，或以文件形式返回

### 微信返回示例

```text
最近100行：

分析完成

发现：
1. SQL性能问题
2. Redis锁释放问题
```

### 验收标准

- 日志文件不存在时返回明确提示
- 日志读取失败时记录错误日志
- 默认最多返回最近 100 行

## 7.6 Agent 运行状态分析

### 需求描述

自动识别 Claude 是否疑似卡住。

### 判断依据

- 最近 5 分钟日志是否变化
- 如果日志超过 5 分钟未更新，标记为疑似卡住

### 返回示例

```text
Claude状态：
运行中
```

或：

```text
Claude状态：
疑似卡住
最后输出时间：
32分钟前
```

### 验收标准

- 能读取 Claude 日志最后修改时间
- 支持配置卡住阈值，默认 5 分钟
- 日志不存在时返回未知状态

## 7.7 任务派发

### 需求描述

通过微信派发简单 Claude 任务。

### 微信命令

```text
claude 分析订单模块
claude 检查SQL性能
claude 审查代码
```

### 后台执行

```bash
claude -p "分析订单模块"
```

### 返回示例

```text
任务已提交

任务ID：
202606180001
```

### 验收标准

- 创建任务记录
- 返回任务 ID
- 后台异步执行，不阻塞微信回复
- 任务命令通过安全校验
- 禁止危险命令

## 7.8 任务查询

### 需求描述

查询最近任务列表。

### 微信命令

```text
任务列表
```

### 返回字段

- 任务 ID
- 状态
- 开始时间
- 结束时间
- 耗时

### 验收标准

- 默认返回最近 10 条任务
- 支持状态：pending、running、success、failed
- 失败任务显示错误摘要

## 7.9 任务完成通知

### 需求描述

Claude 任务完成后主动推送微信。

### 返回示例

```text
Claude任务完成

任务ID：
202606180001

耗时：
12分钟

结果：
发现5个问题
```

### 验收标准

- 任务完成后主动通知发起人
- 任务失败时也主动通知
- 通知失败时记录日志，不影响任务状态

## 8. 微信命令设计

| 命令 | 功能 |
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
| claude <任务内容> | 派发 Claude 任务 |
| 任务列表 | 查询最近任务 |
| 帮助 | 返回命令列表 |

## 9. Wechaty 需求

### 9.1 基础能力

- 支持文本消息
- 支持图片消息
- 支持主动推送
- 支持文件传输助手
- 支持指定联系人白名单

### 9.2 消息流程

```text
消息监听
  ↓
白名单校验
  ↓
命令解析
  ↓
调用 FastAPI
  ↓
回复微信
  ↓
记录审计
```

### 9.3 白名单

仅允许指定微信 ID 使用系统。

```yaml
wechat:
  whitelist:
    - wxid_xxx
    - wxid_xxx
```

## 10. 安全设计

## 10.1 白名单

- 所有微信命令必须先校验白名单
- 非白名单用户直接忽略或返回无权限
- 文件传输助手可通过配置单独允许

## 10.2 命令审计

记录以下字段：

- 时间
- 微信用户
- 命令
- 执行结果
- 是否成功
- 错误摘要

存储位置：SQLite。

## 10.3 任务权限

危险命令禁止执行。

禁止关键词：

- `rm -rf`
- `shutdown`
- `reboot`
- `sudo`
- `launchctl`
- `chmod 777`
- `mkfs`
- `dd if=`

任务派发仅允许转换为固定格式：

```bash
claude -p "<用户任务内容>"
```

不得直接拼接执行任意 Shell。

## 10.4 截图隐私

- 应用窗口截图失败时不得自动改为全屏截图
- 全屏截图命令必须显式使用 `截图`
- 截图文件可配置保留天数，默认 7 天

## 11. API 设计

### 11.1 状态 API

```http
GET /api/status
GET /api/status/agents
GET /api/status/agents/{agent_name}
```

### 11.2 截图 API

```http
POST /api/screenshot/desktop
POST /api/screenshot/window/{agent_name}
```

### 11.3 日志 API

```http
GET /api/logs/{agent_name}?lines=100
GET /api/logs/{agent_name}/health
```

### 11.4 任务 API

```http
POST /api/tasks
GET /api/tasks
GET /api/tasks/{task_id}
```

### 11.5 微信 API

```http
POST /api/wechat/command
POST /api/wechat/push
```

## 12. 数据模型

### 12.1 Task

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| id | str | 任务 ID |
| agent | str | agent 名称 |
| prompt | str | 任务内容 |
| status | str | pending/running/success/failed |
| requester | str | 微信用户 ID |
| started_at | datetime | 开始时间 |
| ended_at | datetime | 结束时间 |
| duration_seconds | int | 耗时 |
| result_summary | str | 结果摘要 |
| error | str | 错误摘要 |
| created_at | datetime | 创建时间 |
| updated_at | datetime | 更新时间 |

### 12.2 Audit

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| id | int | 自增 ID |
| user_id | str | 微信用户 ID |
| command | str | 原始命令 |
| success | bool | 是否成功 |
| result | str | 执行结果摘要 |
| error | str | 错误摘要 |
| created_at | datetime | 创建时间 |

## 13. 配置文件

`config.yaml` 示例：

```yaml
app:
  host: 0.0.0.0
  port: 8080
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

## 14. 日志设计

### 14.1 日志文件

```text
logs/
├── app.log
├── claude.log
└── codex.log
```

### 14.2 日志要求

- 应用启动、关闭记录日志
- API 错误记录堆栈
- 微信命令记录用户、命令、结果
- 任务开始、完成、失败记录日志
- 日志文件按大小或日期轮转

## 15. 部署需求

## 15.1 服务启动

```bash
uvicorn app:app --host 0.0.0.0 --port 8080
```

## 15.2 一键启动脚本

`scripts/start.sh`：

```bash
#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8080
```

## 15.3 launchd

生成文件：`scripts/com.agent.monitor.plist`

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
    <string>/Users/gali/JobProjects/wx/agent-monitor/scripts/start.sh</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/Users/gali/JobProjects/wx/agent-monitor</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/Users/gali/JobProjects/wx/agent-monitor/logs/launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/gali/JobProjects/wx/agent-monitor/logs/launchd.err.log</string>
</dict>
</plist>
```

加载命令：

```bash
launchctl load ~/Library/LaunchAgents/com.agent.monitor.plist
```

## 16. 测试要求

### 16.1 单元测试

覆盖核心逻辑：

- 命令解析
- 白名单校验
- 危险命令过滤
- Agent 进程识别
- Claude 卡住判断
- 任务状态流转

### 16.2 集成测试

- `/api/status` 能返回系统状态
- `/api/screenshot/desktop` 能生成截图
- `/api/tasks` 能提交任务
- 微信命令能映射到正确 API

### 16.3 验收测试

- 发送 `状态` 返回系统状态
- 发送 `截图` 返回图片
- 发送 `claude日志` 返回最近日志
- 发送 `claude 分析订单模块` 返回任务 ID
- 任务完成后收到主动通知

## 17. 兼容性要求

- 优先兼容 macOS Sonoma
- 优先兼容 macOS Sequoia
- Python 3.12+
- Apple Silicon Mac Mini 优先
- Intel Mac 可兼容但非优先

## 18. 后续扩展

未来支持：

- RustDesk 状态监控
- Docker 容器监控
- PostgreSQL 监控
- Git 仓库状态
- Cursor Agent 监控
- Gemini CLI 监控
- GitHub Actions 监控
- MCP 服务监控
- Home Assistant 集成

## 19. 里程碑

### M1：基础监控

- FastAPI 项目结构
- 配置加载
- 系统状态 API
- Agent 进程状态 API

### M2：微信接入

- Wechaty 消息监听
- 白名单
- 命令解析
- 状态/帮助命令回复

### M3：截图与日志

- 桌面截图
- 窗口截图
- Claude/Codex 日志查看
- 卡住判断

### M4：任务系统

- Claude 任务提交
- SQLite 任务记录
- 任务列表
- 任务完成通知

### M5：部署与文档

- launchd 自启动
- 一键启动脚本
- 单元测试
- README 与安装文档

## 20. 验收清单

- [ ] 代码模块化
- [ ] 类型注解完整
- [ ] 日志完善
- [ ] 异常处理完善
- [ ] README 完整
- [ ] 单元测试覆盖核心逻辑
- [ ] 支持后续插件化扩展
- [ ] 兼容 macOS Sonoma / Sequoia
- [ ] 提供完整安装文档
- [ ] 提供一键启动脚本
