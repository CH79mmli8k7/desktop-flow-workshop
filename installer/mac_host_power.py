"""为已安装的 macOS 主电脑生成可选的接电防休眠登录项，不修改应用签名。"""
from __future__ import annotations

import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile


LABEL = "local.desktopflow.workshop.coordinator"
POWER_LABEL = LABEL + ".ac-power"


def power_plist() -> bytes:
    # -s 仅接电时阻止系统睡眠。-w 在主电脑服务退出时释放断言。
    # 登录顺序不定，服务重启后也需要重新取得进程号。
    script = r"""
service=gui/$(/usr/bin/id -u)/local.desktopflow.workshop.coordinator
pid=$(/bin/launchctl print "$service" 2>/dev/null | /usr/bin/awk '$1=="pid" && $2=="=" && $3~/^[0-9]+$/ {print $3; exit}')
[ -n "$pid" ] && [ "$pid" -gt 1 ] || exit 0
exec /usr/bin/caffeinate -s -w "$pid"
""".strip()
    return plistlib.dumps({
        "Label": POWER_LABEL,
        "ProgramArguments": ["/bin/sh", "-c", script],
        "RunAtLoad": True,
        "StartInterval": 15,
        "ProcessType": "Background",
        "Umask": 0o077,
    })


def install() -> None:
    if sys.platform != "darwin" or os.getuid() == 0:
        raise RuntimeError("请用 Mac 主电脑的桌面账户运行。")
    agents = Path.home() / "Library/LaunchAgents"
    service = plistlib.loads((agents / (LABEL + ".plist")).read_bytes())
    if service.get("Label") != LABEL or Path(service["ProgramArguments"][-1]).name != "posix_host.py":
        raise RuntimeError("主电脑登录项与安装配置不符。")
    domain = f"gui/{os.getuid()}"

    def loaded(label: str) -> bool:
        return subprocess.run(["/bin/launchctl", "print", f"{domain}/{label}"],
                              capture_output=True, timeout=10).returncode == 0

    if not loaded(LABEL):
        raise RuntimeError("请先在 Mac 桌面账户中启动主电脑服务。")
    target = agents / (POWER_LABEL + ".plist")
    data = power_plist()
    if target.exists():
        if target.read_bytes() != data:
            raise RuntimeError("检测到不同的同名登录项，已保留原文件。")
    else:
        with tempfile.NamedTemporaryFile(dir=agents, delete=False) as f:
            f.write(data)
        Path(f.name).replace(target)
    if not loaded(POWER_LABEL):
        subprocess.run(["/bin/launchctl", "bootstrap", domain, str(target)], check=True, timeout=20)
    print("已启用主电脑接电防休眠。")


if __name__ == "__main__":
    install()
