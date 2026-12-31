"""macOS 安装验收。仅在显式指定 --mac-check 时执行。"""
import os
import sys

from posix_host import read_host, support_dir, write_private


def report(message):
    write_private(support_dir() / "mac-check.txt", (message + "\n").encode("utf-8"))


def check_installation(app, settings):
    import Quartz
    import HIServices
    import collaboration
    from posix_setup import configure_role, installation_role, ready

    root = support_dir()
    stage = "安装角色"
    try:
        report("正在核对安装角色")
        role = installation_role(root, settings)
        if "--setup-main" in sys.argv:
            if role not in ("", "main"):
                report("现有电脑角色不允许覆盖")
                return 1
            stage = "主电脑自动配置"
            report("正在配置主电脑和系统钥匙串")
            configure_role(root, settings, "main")
        elif role != "main":
            report("请先安装主电脑")
            return 1
        stage = "钥匙串"
        config = read_host(root / "host")
        collaboration._credential_cipher.cache_clear()
        for key in ("dsn", "admin_token"):
            wrapped = settings.value("collaboration/" + key, "")
            if not wrapped.startswith("vault:") or collaboration.unprotect_secret(wrapped) != config[key]:
                raise RuntimeError("本机凭据校验失败")
        stage = "后台服务"
        if not ready(config):
            raise RuntimeError("主电脑服务尚未就绪")
        report("钥匙串与协同服务通过")
        work = Quartz.CGSessionCopyCurrentDictionary() or {}
        if work.get("CGSSessionScreenIsLocked", False) or not Quartz.CGGetActiveDisplayList(16,None,None)[2]:
            report("钥匙串与协同服务通过，需解锁桌面")
            return 2
        stage = "辅助功能"
        ax = HIServices.AXIsProcessTrusted()
        screen = Quartz.CGPreflightScreenCaptureAccess()
        if not ax and "--request-access" in sys.argv:
            HIServices.AXIsProcessTrustedWithOptions({HIServices.kAXTrustedCheckOptionPrompt:True})
        elif not screen and "--request-access" in sys.argv:
            report("钥匙串与协同服务通过，正在请求屏幕录制")
            Quartz.CGRequestScreenCaptureAccess()
        report(f"钥匙串与协同服务通过，辅助功能={bool(ax)}，屏幕录制={bool(screen)}")
        if not (ax and screen):
            return 2
        if "--test-input" in sys.argv:
            stage = "键鼠测试"
            return test_input(app)
        return 0
    except Exception as exc:
        import traceback
        frames = traceback.extract_tb(exc.__traceback__)
        report(f"{stage}失败，{type(exc).__name__}，{frames[-1].name} {frames[-1].lineno}")
        return 1


def test_input(app):
    """只在本进程的测试窗口操作。失去焦点时停止，不打印或写入用户剪贴板。"""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from AppKit import NSWorkspace, NSApplication, NSPasteboard, NSPasteboardItem
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QWidget, QLabel, QLineEdit, QVBoxLayout, QPushButton
    from core import default_step, new_project
    from executor import WorkflowExecutor
    import platform_support

    platform_support.desktop_check()
    window = QWidget()
    window.setWindowTitle("桌面流程工坊 · 键鼠测试")
    window.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
    box = QVBoxLayout(window)
    note = QLabel("正在验证鼠标、键盘和中文输入，请稍候…")
    marker = QLabel("测试区域")
    marker.setAlignment(Qt.AlignCenter)
    marker.setStyleSheet("background: #18765b; color: white; padding: 12px")
    field = QLineEdit()
    button = QPushButton("测试点击")
    hits = []
    button.clicked.connect(lambda: hits.append(True))
    for widget in (note, marker, field, button):
        box.addWidget(widget)
    window.resize(460, 230)
    window.show()
    window.raise_()
    NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
    window.activateWindow()
    button.setFocus()
    executor = WorkflowExecutor(support_dir(), new_project())
    def delay(seconds):
        end = time.monotonic()+seconds
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(.01)
    def active():
        return (window.isVisible() and window.isActiveWindow() and
                NSWorkspace.sharedWorkspace().frontmostApplication().processIdentifier() == os.getpid())
    def check(condition, msg):
        if not condition:
            report(msg)
            raise InterruptedError
    def run(fn, *args):
        delay(.25)
        check(active(), "窗口失去焦点，已停止测试 "+fn.__name__+" "+str(len(hits)))
        task = pool.submit(fn, *args)
        while not task.done():
            delay(.02)
        task.result()
        delay(.28)
    delay(.8)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            check(active(), "测试窗口未激活")
            p = marker.mapToGlobal(marker.rect().topLeft())
            image, _ = executor._grab_screen((p.x()+10, p.y()+10, 8, 8))
            r, g, b = image.convert("RGB").getpixel((3,3))
            check(g > r+35 and g > b+8, "未识别到测试窗口色块")
            report("测试窗口截图通过")
            for widget in (button, field):
                pt = widget.mapToGlobal(widget.rect().center())
                run(executor._click, dict(default_step("click"), x=pt.x(), y=pt.y()))
            check(len(hits)==1 and field.hasFocus(), "未收到鼠标点击或输入框未聚焦")
            report("鼠标点击通过")
            run(executor.backend.press,"1")
            check(field.text()=="1" and field.hasFocus(), "数字键输入未通过")
            report("数字键输入通过")
            board = NSPasteboard.generalPasteboard()
            saved = []
            for item in board.pasteboardItems() or []:
                copy = NSPasteboardItem.alloc().init()
                for kind in item.types():
                    data = item.dataForType_(kind)
                    check(data is not None and copy.setData_forType_(data, kind),
                          "剪贴板内容不宜替换，已停止粘贴测试")
                saved.append(copy)
            sample = "工坊测试123"
            check(field.hasFocus(), "输入框未聚焦，已停止测试")
            try:
                executor.project["settings"]["restore_clipboard"] = False
                run(executor._type_text, dict(default_step("text"), text=sample, clear_first=True), {})
                check(field.text()==sample, "组合键或中文粘贴未通过")
            finally:
                if executor.clipboard.paste()==sample:
                    board.clearContents()
                    if saved:
                        board.writeObjects_(saved)
            report("钥匙串、协同、测试区截图、鼠标单击、数字键、组合键、中文粘贴均通过")
            note.setText("键鼠和中文输入测试通过")
            delay(.6)
            return 0
    except InterruptedError:
        return 1
    finally:
        window.close()


if __name__ == "__main__":
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication
    from core import APP_NAME

    application = QApplication(sys.argv)
    application.setApplicationName(APP_NAME)
    application.setOrganizationName("DesktopFlowWorkshop")
    raise SystemExit(check_installation(application, QSettings("DesktopFlowWorkshop", APP_NAME)))
