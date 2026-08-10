from __future__ import annotations

from fastapi import BackgroundTasks
from sqlalchemy.orm import Session

from services.pi_workbench_service import respond_to_blocker
from schemas import WechatCommandOut
from services.format_service import divider, format_dt, format_duration, truncate_text
from services.log_service import get_log_health, read_claude_activity, read_tail
from services.monitor_service import format_status_text, get_system_status
from services.power_service import sleep_display, wake_display
from services.process_service import get_agent_status
from services.screenshot_service import capture_desktop, capture_window
from services.security_service import is_allowed_user
from services.state_service import get_agent_session, get_work_dir, set_agent_session, set_work_dir
from services.task_service import cancel_task, create_task, list_running_tasks, list_tasks, run_claude_task

HELP_TEXT = """📟 Agent Monitor
━━━━━━━━━━━━━━

基础命令
• 状态
• 帮助 / /help
• 状态 / /status
• 任务列表 / /tasks

截图
• 截图
• codex截图
• claude截图
• cursor截图
• chrome截图

日志
• claude日志
• codex日志

Agent状态
• codex
• claude
• cursor
• chrome
• vscode

任务派发
• claude 分析订单模块
• codex 审查当前项目

增强命令
• /dir 查看工作目录
• /dir /path/to/project 设置工作目录
• /dir reset 重置工作目录
• /ps 查看运行中任务
• /cancel 取消最近任务
• /cancel <任务ID> 取消指定任务
• /codex session 查看Codex上下文
• /codex new 重置Codex上下文
• /codex resume <id> 绑定Codex会话
• /wake 唤醒屏幕
• /sleep-display 息屏"""

AGENT_COMMANDS = {"codex", "claude", "cursor", "chrome", "vscode"}
LOG_COMMANDS = {"claude日志": "claude", "codex日志": "codex"}
SCREENSHOT_COMMANDS = {"codex截图": "codex", "claude截图": "claude", "cursor截图": "cursor", "chrome截图": "chrome"}


def _format_agent(name: str) -> str:
    status = get_agent_status(name)
    title = f"🤖 {name} 状态"
    if not status.running:
        return f"{title}\n{divider()}\n⚪ 未运行"
    return "\n".join(
        [
            title,
            divider(),
            "🟢 运行中",
            f"PID      {status.pid}",
            f"CPU      {status.cpu}%",
            f"Memory   {status.memory} MB",
            f"Uptime   {format_duration(status.uptime_seconds)}",
        ]
    )


def _format_tasks(db: Session) -> str:
    tasks = list_tasks(db, 10)
    if not tasks:
        return "📋 任务列表\n━━━━━━━━━━━━━━\n暂无任务"
    lines = ["📋 任务列表", divider()]
    for task in tasks:
        icon = {"pending": "⏳", "running": "🔄", "success": "✅", "failed": "❌"}.get(task.status, "•")
        lines.extend(
            [
                f"{icon} {task.id}",
                f"Agent    {task.agent}",
                f"Status   {task.status}",
                f"Start    {format_dt(task.started_at or task.created_at)}",
                f"Cost     {format_duration(task.duration_seconds)}",
                "",
            ]
        )
    return "\n".join(lines).strip()


def _format_log(title: str, content: str) -> str:
    return f"📜 {title}\n{divider()}\n{truncate_text(content, 3500)}"


def _format_runtime(db: Session, requester: str) -> str:
    running = list_running_tasks(db, requester)
    work_dir = get_work_dir()
    claude_session = get_agent_session("claude", requester)
    codex_session = get_agent_session("codex", requester)
    lines = [
        "🧭 Runtime",
        divider(),
        f"WorkDir  {work_dir or '默认'}",
        f"Claude   {claude_session or '未建立'}",
        f"Codex    {codex_session or '未建立'}",
        "",
    ]
    if not running:
        lines.append("当前没有运行中的后台任务")
        return "\n".join(lines)
    lines.append("Running")
    for task in running:
        lines.extend([f"🔄 {task.id}", f"Agent    {task.agent}", f"Prompt   {truncate_text(task.prompt, 160)}", ""])
    return "\n".join(lines).strip()


def _handle_slash_command(text: str, user_id: str, db: Session) -> WechatCommandOut | None:
    if text in {"/help", "/start"}:
        return WechatCommandOut(content=HELP_TEXT)
    if text == "/status":
        return WechatCommandOut(content=format_status_text(get_system_status()))
    if text == "/tasks":
        return WechatCommandOut(content=_format_tasks(db))
    if text.startswith("/block "):
        parts = text.split(maxsplit=3)
        if len(parts) < 3:
            return WechatCommandOut(content="❌ 阻塞处理\n━━━━━━━━━━━━━━\n用法：/block <阻塞ID> allow [处理说明] 或 /block <阻塞ID> reject <原因>")
        blocker_id, action = parts[1], parts[2].lower()
        value = parts[3].strip() if len(parts) == 4 else None
        if action in {"allow", "approve", "允许"}:
            approved = True
        elif action in {"reject", "拒绝"}:
            approved = False
        else:
            return WechatCommandOut(content="❌ 阻塞处理\n━━━━━━━━━━━━━━\n操作只能是 allow 或 reject")
        try:
            respond_to_blocker(blocker_id, approved, value)
        except (ValueError, RuntimeError) as exc:
            return WechatCommandOut(content=f"❌ 阻塞处理失败\n{divider()}\n{exc}")
        result = "已允许，Pi 将继续执行" if approved else "已拒绝，Pi 将停止当前操作"
        return WechatCommandOut(content=f"✅ 阻塞已处理\n{divider()}\n{result}")
    if text == "/ps":
        return WechatCommandOut(content=_format_runtime(db, user_id))
    if text.startswith("/dir"):
        value = text.removeprefix("/dir").strip()
        try:
            path = set_work_dir(value if value else None) if value else get_work_dir()
        except ValueError as exc:
            return WechatCommandOut(content=f"❌ 工作目录设置失败\n{divider()}\n{exc}")
        action = "当前" if not value else "已设置"
        suffix = ""
        if value:
            set_agent_session("claude", user_id, None)
            set_agent_session("codex", user_id, None)
            suffix = "\nClaude/Codex上下文已重置"
        return WechatCommandOut(content=f"📁 工作目录\n{divider()}\n{action}  {path or '默认'}{suffix}")
    if text.startswith("/cancel"):
        task_id = text.removeprefix("/cancel").strip() or None
        task = cancel_task(db, user_id, task_id)
        if task is None:
            return WechatCommandOut(content=f"🛑 取消任务\n{divider()}\n没有可取消的运行中任务")
        return WechatCommandOut(content=f"🛑 已取消任务\n{divider()}\n任务ID  {task.id}\n状态    {task.status}")
    if text.startswith("/codex"):
        action = text.removeprefix("/codex").strip()
        if action in {"", "session"}:
            session_id = get_agent_session("codex", user_id)
            return WechatCommandOut(content=f"🧠 Codex上下文\n{divider()}\nSession  {session_id or '未建立'}")
        if action in {"new", "reset"}:
            set_agent_session("codex", user_id, None)
            return WechatCommandOut(content=f"🧠 Codex上下文\n{divider()}\n已重置。下一次 codex 任务会新建会话。")
        if action.startswith("resume "):
            session_id = action.removeprefix("resume ").strip()
            if not session_id:
                return WechatCommandOut(content=f"❌ 缺少 Codex session id\n{divider()}\n用法：/codex resume <session_id>")
            set_agent_session("codex", user_id, session_id)
            return WechatCommandOut(content=f"🧠 Codex上下文\n{divider()}\n已绑定  {session_id}")
        return WechatCommandOut(content=f"❓ 未知 Codex 命令\n{divider()}\n可用：/codex session / /codex new / /codex resume <id>")
    if text == "/screenshot":
        result = capture_desktop()
        return WechatCommandOut(type="image", content="🖼 当前桌面截图", path=result.path)
    if text == "/wake":
        return WechatCommandOut(content=f"💡 唤醒屏幕\n{divider()}\n{wake_display()}")
    if text == "/sleep-display":
        return WechatCommandOut(content=f"🌙 息屏\n{divider()}\n{sleep_display()}")
    return None


def handle_wechat_command(user_id: str, command: str, db: Session, background_tasks: BackgroundTasks) -> WechatCommandOut:
    text = command.strip()
    if not is_allowed_user(user_id):
        return WechatCommandOut(content="⛔ 无权限")

    if text.startswith("/"):
        slash_result = _handle_slash_command(text, user_id, db)
        if slash_result is not None:
            return slash_result

    if text in {"帮助", "help", "?"}:
        return WechatCommandOut(content=HELP_TEXT)
    if text == "状态":
        return WechatCommandOut(content=format_status_text(get_system_status()))
    if text == "截图":
        result = capture_desktop()
        return WechatCommandOut(type="image", content="🖼 当前桌面截图", path=result.path)
    if text in {"唤醒", "亮屏"}:
        return WechatCommandOut(content=f"💡 唤醒屏幕\n{divider()}\n{wake_display()}")
    if text in {"息屏", "关闭屏幕"}:
        return WechatCommandOut(content=f"🌙 息屏\n{divider()}\n{sleep_display()}")
    if text in AGENT_COMMANDS:
        if text == "claude":
            health = get_log_health("claude")
            suffix = ""
            if health.status == "stuck":
                suffix = f"\n\n⚠️ Claude疑似卡住\n最后输出：{health.idle_minutes}分钟前"
            elif health.status == "running":
                suffix = "\n\n✅ Claude日志仍在更新"
            return WechatCommandOut(content=_format_agent(text) + suffix)
        return WechatCommandOut(content=_format_agent(text))
    if text in LOG_COMMANDS:
        agent = LOG_COMMANDS[text]
        if agent == "claude":
            return WechatCommandOut(content=_format_log("Claude最近活动", read_claude_activity(30)))
        content = read_tail(agent, 100).strip()
        if not content:
            return WechatCommandOut(content="📜 Codex日志\n━━━━━━━━━━━━━━\n暂无可读日志。建议使用 codex截图 查看当前窗口。")
        return WechatCommandOut(content=_format_log("Codex最近100行", content))
    if text in SCREENSHOT_COMMANDS:
        try:
            result = capture_window(SCREENSHOT_COMMANDS[text])
            return WechatCommandOut(type="image", content=f"🖼 {text}", path=result.path)
        except Exception as exc:
            return WechatCommandOut(content=f"❌ {text}失败\n{divider()}\n{exc}")
    if text == "任务列表":
        return WechatCommandOut(content=_format_tasks(db))
    for agent_name, display_name in {"claude": "Claude", "codex": "Codex"}.items():
        prefix = f"{agent_name} "
        if text.startswith(prefix):
            prompt = text.removeprefix(prefix).strip()
            task = create_task(db, agent_name, prompt, user_id)
            background_tasks.add_task(run_claude_task, task.id)
            return WechatCommandOut(content=f"🚀 {display_name}任务已提交\n{divider()}\n任务ID  {task.id}\n状态    pending\n内容    {truncate_text(prompt, 500)}")

    return WechatCommandOut(content="❓ 未知命令\n发送“帮助”查看命令列表")
