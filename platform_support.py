"""操作系统差异集中在此处，不改变协同项目的序列化内容。"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any


def launch_settings(step: dict[str, Any]) -> tuple[str, str, str]:
    suffix = {"darwin": "macos", "linux": "linux"}.get(sys.platform)
    if suffix and str(step.get(f"application_path_{suffix}", "")).strip():
        return (str(step[f"application_path_{suffix}"]), str(step.get(f"arguments_{suffix}", "")), "")
    return (str(step.get("application_path", "")), str(step.get("arguments", "")),
            str(step.get("working_directory", "")))


def launch_native(application: Path, arguments: str, cwd: Path) -> None:
    if sys.platform == "win32":
        if arguments:
            os.startfile(str(application), "open", arguments, str(cwd))
        else:
            os.startfile(str(application), "open", cwd=str(cwd))
        return
    args = shlex.split(arguments)
    if sys.platform == "darwin" and application.suffix.lower() == ".app":
        command = ["/usr/bin/open", "-a", str(application)]
        if args:
            command.extend(["--args", *args])
        subprocess.run(command, cwd=cwd, check=True, timeout=15)
    elif application.is_file() and os.access(application, os.X_OK):
        subprocess.Popen([str(application.resolve()), *args], cwd=cwd, start_new_session=True)
    else:
        raise RuntimeError("请选择本机的可执行程序或 macOS 应用。")


def desktop_check() -> None:
    if sys.platform == "linux":
        if os.environ.get("XDG_SESSION_TYPE") == "wayland" or not os.environ.get("DISPLAY"):
            raise RuntimeError("键鼠自动化需要 X11 桌面。请在登录时选择 Xorg 会话。")
    elif sys.platform == "darwin":
        import Quartz
        import HIServices

        if not HIServices.AXIsProcessTrusted():
            raise RuntimeError("请在系统设置的“隐私与安全性 → 辅助功能”允许本应用控制键鼠，然后重新启动。")
        if not Quartz.CGPreflightScreenCaptureAccess():
            raise RuntimeError("请在系统设置的“隐私与安全性 → 屏幕录制”允许本应用截屏，然后重新启动。")


def mac_desktop_bounds() -> tuple[int, int, int, int]:
    import Quartz

    error, displays, count = Quartz.CGGetActiveDisplayList(32, None, None)
    if error or not count:
        raise RuntimeError("无法获取显示器范围")
    rects = [Quartz.CGDisplayBounds(display) for display in displays[:count]]
    left, top = min(r.origin.x for r in rects), min(r.origin.y for r in rects)
    right = max(r.origin.x + r.size.width for r in rects)
    bottom = max(r.origin.y + r.size.height for r in rects)
    return int(left), int(top), int(right - left), int(bottom - top)


def _mac_windows():
    import Quartz

    options = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
    for item in Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or []:
        if item.get(Quartz.kCGWindowLayer) == 0:
            yield item[Quartz.kCGWindowOwnerPID], str(item.get(Quartz.kCGWindowName) or "")


def active_title() -> str:
    if sys.platform == "darwin":
        from AppKit import NSWorkspace

        pid = NSWorkspace.sharedWorkspace().frontmostApplication().processIdentifier()
        return next((title for owner, title in _mac_windows() if owner == pid), "")
    return subprocess.check_output(
        ["xdotool", "getactivewindow", "getwindowname"], text=True, timeout=3
    ).strip()


def activate_window(expected: str) -> None:
    if sys.platform == "darwin":
        from AppKit import NSRunningApplication, NSApplicationActivateIgnoringOtherApps

        for pid, title in _mac_windows():
            if expected.casefold() in title.casefold():
                app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
                if app and app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps):
                    return
    else:
        import re
        matches = subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--name", re.escape(expected)],
            capture_output=True, text=True, timeout=4,
        )
        for identifier in matches.stdout.splitlines():
            if identifier.isdigit():
                subprocess.run(["xdotool", "windowactivate", "--sync", identifier], check=True, timeout=4)
                return
    raise RuntimeError(f"未找到可激活的目标窗口“{expected}”")
