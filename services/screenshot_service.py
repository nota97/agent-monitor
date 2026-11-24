from __future__ import annotations

import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

from schemas import ScreenshotResult
from settings import get_settings


def _screenshot_dir() -> Path:
    path = get_settings().resolve_path(get_settings().screenshot.path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _run_screencapture(path: Path, rect: tuple[int, int, int, int] | None = None) -> None:
    cmd = ["screencapture", "-x"]
    if rect:
        x, y, width, height = rect
        cmd.extend(["-R", f"{x},{y},{width},{height}"])
    cmd.append(str(path))
    subprocess.run(cmd, check=True, timeout=15)


def _ensure_snipaste_running() -> Path:
    cfg = get_settings().screenshot
    snipaste = Path(cfg.snipaste_path)
    if not snipaste.exists():
        raise RuntimeError(f"Snipaste 不存在: {snipaste}")

    subprocess.run(["open", "-a", "Snipaste"], check=False, timeout=5)
    for _ in range(20):
        result = subprocess.run(["pgrep", "-x", "Snipaste"], capture_output=True, text=True)
        if result.returncode == 0:
            time.sleep(1.0)
            return snipaste
        time.sleep(0.3)
    raise RuntimeError("Snipaste 未能启动")


def _run_snipaste(path: Path, rect: tuple[int, int, int, int] | None = None) -> None:
    cfg = get_settings().screenshot
    snipaste = _ensure_snipaste_running()
    cmd = [str(snipaste), "snip"]
    if rect:
        x, y, width, height = rect
        cmd.extend(["--area", str(x), str(y), str(width), str(height)])
    else:
        cmd.append("--full")
    cmd.extend(["-o", str(path)])

    subprocess.run(cmd, check=True, timeout=5)
    _wait_for_complete_screenshot(path, max(cfg.block_seconds * 10, 10))


def _wait_for_complete_screenshot(path: Path, attempts: int) -> None:
    last_size = 0
    stable_checks = 0
    for _ in range(attempts):
        size = path.stat().st_size if path.exists() else 0
        if size > 0 and size == last_size:
            stable_checks += 1
            if stable_checks >= 5:
                return
        else:
            stable_checks = 0
        last_size = size
        time.sleep(0.1)
    raise RuntimeError("Snipaste 截图失败，请确认 Snipaste 已启动且拥有屏幕录制权限")


def _capture(path: Path, rect: tuple[int, int, int, int] | None = None) -> None:
    provider = get_settings().screenshot.provider.lower()
    if provider == "snipaste":
        _run_snipaste(path, rect)
        return
    if provider == "screencapture":
        _run_screencapture(path, rect)
        return
    raise RuntimeError(f"未知截图 provider: {provider}")


def _screen_bounds() -> list[tuple[str, int, int, int, int]]:
    script = """
import AppKit
for screen in NSScreen.screens {
    let f = screen.frame
    print("\\(screen.localizedName)|\\(Int(f.origin.x))|\\(Int(f.origin.y))|\\(Int(f.width))|\\(Int(f.height))")
}
"""
    result = subprocess.run(["swift", "-e", script], capture_output=True, text=True, timeout=15)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "读取屏幕坐标失败")

    screens: list[tuple[str, int, int, int, int]] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split("|")
        if len(parts) != 5:
            continue
        name, x, y, width, height = parts
        # Snipaste 的 area 使用逻辑坐标；当前上下错位双屏布局下负 y 归零更稳定。
        screens.append((name, int(x), max(0, int(y)), int(width), int(height)))
    return sorted(screens, key=lambda item: item[1])


def capture_desktop_screens() -> list[ScreenshotResult]:
    try:
        screens = _screen_bounds()
    except Exception:
        return [capture_desktop()]

    if not screens:
        return [capture_desktop()]

    results: list[ScreenshotResult] = []
    for index, (_, x, y, width, height) in enumerate(screens, start=1):
        filename = f"screen-{index}-{datetime.now():%Y%m%d-%H%M%S}.png"
        path = _screenshot_dir() / filename
        _capture(path, (x, y, width, height))
        results.append(ScreenshotResult(path=str(path), filename=filename))
    return results


def capture_desktop() -> ScreenshotResult:
    filename = f"desktop-{datetime.now():%Y%m%d-%H%M%S}.png"
    path = _screenshot_dir() / filename
    _capture(path)
    return ScreenshotResult(path=str(path), filename=filename)


def _window_bounds(app_name: str, bundle_id: str | None = None) -> tuple[int, int, int, int]:
    target = ["open", "-b", bundle_id] if bundle_id else ["open", "-a", app_name]
    activated = subprocess.run(target, capture_output=True, text=True, timeout=5)
    if activated.returncode != 0:
        raise RuntimeError(activated.stderr.strip() or f"无法激活应用: {app_name}")

    script = '''
import AppKit
import CoreGraphics
import Foundation

let environment = ProcessInfo.processInfo.environment
let appName = environment["WINDOW_APP_NAME"] ?? ""
let bundleID = environment["WINDOW_BUNDLE_ID"] ?? ""
let applications = NSWorkspace.shared.runningApplications
guard let app = applications.first(where: {
    if !bundleID.isEmpty { return $0.bundleIdentifier == bundleID }
    return $0.localizedName == appName
        || $0.bundleURL?.deletingPathExtension().lastPathComponent == appName
        || $0.executableURL?.lastPathComponent == appName
}) else {
    fputs("未找到运行中的应用: \\(appName)\\n", stderr)
    exit(2)
}

_ = app.activate(options: [.activateAllWindows])
let ownerPID = app.processIdentifier
for _ in 0..<10 {
    let rows = CGWindowListCopyWindowInfo(
        [.optionOnScreenOnly, .excludeDesktopElements],
        kCGNullWindowID
    ) as? [[String: Any]] ?? []

    for row in rows {
        guard let pid = row[kCGWindowOwnerPID as String] as? Int, pid == ownerPID,
              let layer = row[kCGWindowLayer as String] as? Int, layer == 0,
              let bounds = row[kCGWindowBounds as String] as? [String: Any],
              let x = bounds["X"] as? Double,
              let y = bounds["Y"] as? Double,
              let width = bounds["Width"] as? Double,
              let height = bounds["Height"] as? Double,
              width > 100, height > 100 else { continue }
        print("\\(Int(x)),\\(Int(y)),\\(Int(width)),\\(Int(height))")
        exit(0)
    }
    Thread.sleep(forTimeInterval: 0.2)
}

fputs("未找到可见窗口: \\(appName)\\n", stderr)
exit(3)
'''
    env = os.environ.copy()
    env["WINDOW_APP_NAME"] = app_name
    env["WINDOW_BUNDLE_ID"] = bundle_id or ""
    try:
        result = subprocess.run(
            ["swift", "-e", script],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"获取窗口坐标超时: {app_name}") from exc
    if result.returncode != 0 and bundle_id:
        # 应用已运行但尚未创建窗口时，open 可能异步创建窗口，再给它一次机会。
        subprocess.run(["open", "-b", bundle_id], check=False, timeout=5)
        result = subprocess.run(
            ["swift", "-e", script],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"未找到窗口: {app_name}")
    match = re.search(r"(-?\d+),\s*(-?\d+),\s*(\d+),\s*(\d+)", result.stdout.strip())
    if not match:
        raise RuntimeError(f"窗口坐标解析失败: {result.stdout.strip()}")
    return tuple(int(match.group(i)) for i in range(1, 5))  # type: ignore[return-value]


def capture_window(agent_name: str) -> ScreenshotResult:
    cfg = get_settings().agent.get(agent_name)
    if cfg is None:
        raise KeyError(f"unknown agent: {agent_name}")

    app_name = cfg.window_app_name or cfg.process_name
    rect = _window_bounds(app_name, cfg.window_bundle_id)
    if rect[2] <= 0 or rect[3] <= 0:
        raise RuntimeError(f"窗口尺寸异常: {app_name}")

    if cfg.crop_ratio:
        rx, ry, rw, rh = cfg.crop_ratio
        x, y, width, height = rect
        rect = (
            int(x + width * rx),
            int(y + height * ry),
            int(width * rw),
            int(height * rh),
        )

    filename = f"{agent_name}-{datetime.now():%Y%m%d-%H%M%S}.png"
    path = _screenshot_dir() / filename
    _capture(path, rect)
    return ScreenshotResult(path=str(path), filename=filename)
