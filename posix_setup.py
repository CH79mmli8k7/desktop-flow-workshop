"""Linux/macOS 用户级安装向导与后台服务管理。"""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import (QApplication, QDialog, QHBoxLayout, QLabel, QMessageBox,
                               QPushButton, QRadioButton, QVBoxLayout)

from collaboration import (CoordinatorClient, SERVICE_PORT, check_credential_store, protect_secret)
from core import APP_NAME, APP_VERSION
from posix_host import prepare_host, read_host, support_dir, write_private

LABEL = "local.desktopflow.workshop.coordinator"


def service_definition(root: Path) -> tuple[Path, bytes]:
    args = [sys.executable, "-E", "-s", "-B", str(Path(__file__).with_name("posix_host.py").resolve())]
    if sys.platform == "darwin":
        path = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
        return path, plistlib.dumps(dict(
            Label=LABEL, ProgramArguments=args, RunAtLoad=True, KeepAlive=True, ThrottleInterval=15,
            StandardErrorPath=str(root / "service.log"), Umask=0o077, ExitTimeOut=60,
        ))
    path = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user" / (LABEL + ".service")
    quoted = " ".join(json.dumps(s, ensure_ascii=False).replace("%", "%%").replace("$", "$$") for s in args)
    unit = ("[Unit]\nDescription=Desktop Flow Workshop Coordinator\n\n[Service]\n"
            f"ExecStart={quoted}\nUMask=0077\nRestart=on-failure\nRestartSec=15\n"
            "KillMode=mixed\nTimeoutStopSec=65\n\n[Install]\nWantedBy=default.target\n")
    return path, unit.encode()


def _run(*args: str, optional: bool = False) -> bool:
    result = subprocess.run(args, capture_output=True, timeout=75)
    if result.returncode and not optional:
        raise RuntimeError("用户后台服务无法启动，请在已登录的图形桌面中安装，并检查系统后台服务权限。")
    return result.returncode == 0


def ready(config: dict) -> bool:
    try:
        client = CoordinatorClient("127.0.0.1", int(config["port"]), config["fingerprint"],
                                   admin_token=config["admin_token"])
        client.list_workers()
        return True
    except Exception:
        return False


def ensure_service(root: Path, config: dict, upgrade: bool) -> None:
    path, content = service_definition(root)
    changed = not path.exists() or path.read_bytes() != content
    if not changed and not upgrade and ready(config):
        return
    if changed:
        write_private(path, content)
    if sys.platform == "darwin":
        domain = f"gui/{os.getuid()}"
        service = domain + "/" + LABEL
        if _run("launchctl", "print", service, optional=True):
            _run("launchctl", "bootout", service)
            for _ in range(100):
                if not _run("launchctl", "print", service, optional=True):
                    break
                time.sleep(0.2)
        _run("launchctl", "bootstrap", domain, str(path))
    else:
        _run("systemctl", "--user", "daemon-reload")
        _run("systemctl", "--user", "enable", path.name)
        _run("systemctl", "--user", "restart", path.name)
    for _ in range(100):
        if ready(config):
            return
        time.sleep(0.3)
    raise RuntimeError(f"协同服务未通过启动检查，请确认端口 {config['port']} 未被占用。数据目录为 {root}")


def installation_role(root: Path, settings: QSettings) -> str:
    record = root / "installation.json"
    prior = str(settings.value("collaboration/role", "none"))
    if record.exists():
        role = json.loads(record.read_text(encoding="utf-8"))["role"]
        if role not in ("main", "secondary") or (prior in ("main", "secondary") and prior != role):
            raise RuntimeError("已安装角色与原配置不一致，已阻止覆盖。")
        return role
    if (root / "host").exists():
        read_host(root / "host")
        if prior == "secondary":
            raise RuntimeError("检测到副电脑配置与主机数据冲突，已保留原数据。")
        return "main"
    if prior == "main":
        raise RuntimeError("原主机数据目录缺失，已阻止创建空数据库。")
    if prior == "secondary" or settings.value("collaboration/worker_id"):
        return "secondary"
    return ""


def configure_role(root: Path, settings: QSettings, role: str) -> None:
    if role not in ("main", "secondary"):
        raise ValueError("请选择安装角色。")
    previous = installation_role(root, settings)
    if previous and role != previous:
        raise RuntimeError("覆盖安装不能更改主副电脑角色。")
    record = root / "installation.json"
    prior_version = json.loads(record.read_text(encoding="utf-8")).get("version") if record.exists() else None
    if role == "main":
        check_credential_store()
        config = read_host(root / "host") if previous else prepare_host(root / "host", SERVICE_PORT)
        pin = settings.value("collaboration/fingerprint")
        if pin and pin != config["fingerprint"]:
            raise RuntimeError("主机证书与原配对信息不一致，已阻止替换。")
        ensure_service(root, config, previous == "main" and prior_version != APP_VERSION)
        for name in ("dsn", "admin_token"):
            settings.setValue("collaboration/" + name, protect_secret(config[name]))
        settings.setValue("collaboration/host", "127.0.0.1")
        settings.setValue("collaboration/port", config["port"])
        settings.setValue("collaboration/fingerprint", config["fingerprint"])
    settings.setValue("collaboration/role", role)
    settings.sync()
    if settings.status() != QSettings.Status.NoError:
        raise RuntimeError("无法保存本机角色，请检查账户写入权限。")
    if prior_version != APP_VERSION:
        write_private(record, json.dumps({"role": role, "version": APP_VERSION}).encode())


class InstallDialog(QDialog):
    def __init__(self, default: str = "") -> None:
        super().__init__()
        self.setWindowTitle(f"安装{APP_NAME} {APP_VERSION}")
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(14)
        title = QLabel("这台电脑如何参与工作？")
        title.setStyleSheet("font-size:18px; font-weight:600")
        layout.addWidget(title)
        self.main = QRadioButton("主电脑　管理数据、分配任务，也可以参与执行")
        self.secondary = QRadioButton("副电脑　连接主电脑并执行任务")
        self.local = QRadioButton("仅本机使用　暂不启用局域网协同")
        self.main.setChecked(default == "main")
        self.secondary.setChecked(default == "secondary")
        layout.addWidget(self.main)
        layout.addWidget(self.secondary)
        layout.addWidget(self.local)
        hint = QLabel("每个协同组只需一台主电脑。主电脑会自动创建本地数据库，并在当前用户登录时启动后台服务。副电脑无需填写数据库信息。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self.confirm = QPushButton("开始安装")
        self.confirm.setDefault(True)
        self.confirm.setEnabled(bool(self.role()))
        self.confirm.clicked.connect(self.accept)
        buttons.addWidget(self.confirm)
        for button in (self.main, self.secondary, self.local):
            button.toggled.connect(lambda: self.confirm.setEnabled(bool(self.role())))
        layout.addLayout(buttons)

    def role(self) -> str:
        if self.local.isChecked():
            return "local"
        return "main" if self.main.isChecked() else "secondary" if self.secondary.isChecked() else ""


def setup_on_open(settings: QSettings, *, explicit: bool = False) -> bool:
    root = support_dir()
    try:
        previous = installation_role(root, settings)
        if not previous and not explicit and settings.value("collaboration/role") == "local":
            return True
        role = previous
        if not role:
            preset = Path("/var/lib/desktop-flow-workshop/role")
            default = preset.read_text().strip() if sys.platform == "linux" and preset.is_file() else ""
            dialog = InstallDialog(default)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return False
            role = dialog.role()
            if role == "local":
                settings.setValue("collaboration/role", role)
                settings.sync()
                return True
        wait = QLabel("正在检查数据库和协同服务，请稍候…" if role == "main" else "正在配置副电脑…")
        wait.setWindowTitle(APP_NAME)
        wait.setMargin(24)
        wait.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        if not previous:
            wait.show()
            QApplication.processEvents()
        try:
            configure_role(root, settings, role)
        finally:
            wait.close()
        return True
    except Exception as exc:
        QMessageBox.critical(None, "安装配置未完成", str(exc))
        return False
