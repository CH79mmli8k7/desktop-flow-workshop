"""Create a self-contained Debian package or a drag-install macOS app from target files."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import shutil
import stat
import sys
import tarfile
import time
import zipfile

from prepare_cross import CACHE, ROOT, TARGETS, database_archive

sys.path.insert(0, str(ROOT))
from core import APP_VERSION

OUT = ROOT / "dist" / "installer"
SITE = "python/lib/python3.11/site-packages"
SOURCES = ("app.py", "core.py", "executor.py", "collaboration.py", "coordinator_service.py", "platform_support.py",
           "posix_host.py", "posix_setup.py")
PURE = ("pyautogui", "pytweening", "pyscreeze", "pyperclip", "pynput", "mouseinfo",
        "pymsgbox", "rapidocr_onnxruntime")
LAUNCH = """#!/bin/sh
set -eu
unset PYTHONPATH PYTHONHOME QT_PLUGIN_PATH QT_QPA_PLATFORM_PLUGIN_PATH
umask 077
"""
RUN = 'exec "$base/python/bin/python3.11" -E -s -B "$base/workshop/app.py" "$@"\n'
LINUX = LAUNCH + """base=/opt/desktop-flow-workshop
export QT_QPA_PLATFORM=xcb
export PYNPUT_BACKEND=xorg
export QT_ENABLE_HIGHDPI_SCALING=0
""" + RUN
MAC = Path(__file__).with_name("mac_launcher.universal")

DESKTOP = """[Desktop Entry]
Type=Application
Name=桌面流程工坊
GenericName=Desktop Flow Workshop
Exec=/usr/bin/desktop-flow-workshop
Icon=desktop-flow-workshop
Terminal=false
Categories=Office;Utility;
"""
DEPENDS = ("libc6 (>= 2.35), libstdc++6, libgl1, libegl1, libfontconfig1, libfreetype6, libdbus-1-3, "
           "libglib2.0-0 | libglib2.0-0t64, libx11-6, libx11-xcb1, libxext6, libxrender1, libxi6, "
           "libxcb1, libxkbcommon0, libxkbcommon-x11-0, libxcb-cursor0, libxcb-icccm4, libxcb-image0, "
           "libxcb-keysyms1, libxcb-randr0, libxcb-render-util0, libxcb-shm0, libxcb-sync1, libxcb-xfixes0, "
           "libxcb-render0, libxcb-shape0, libxcb-xkb1, libzstd1, libgomp1, zlib1g, "
           "xclip, xdotool, xdg-utils, systemd, gnome-keyring | keepassxc, debconf | debconf-2.0")

# dpkg may run without a desktop. Store a suggestion only, and let the logged-in
# user confirm the role before provisioning a user service or touching any data.
TEMPLATES = """Template: desktop-flow-workshop/role
Type: select
Choices-C: main, secondary
Choices: 主电脑, 副电脑
Default: secondary
Description: 请选择桌面流程工坊的安装角色
 每个协同组选择一台主电脑。首次打开应用时确认角色并自动配置数据库。
"""
CONFIG = """#!/bin/sh
set -e
. /usr/share/debconf/confmodule
if [ ! -f /var/lib/desktop-flow-workshop/role ]; then
    db_input high desktop-flow-workshop/role || true
    db_go || true
fi
"""
POSTINST = """#!/bin/sh
set -e
dir=/var/lib/desktop-flow-workshop
if [ "$1" = configure ] && [ ! -f "$dir/role" ]; then
    . /usr/share/debconf/confmodule
    db_get desktop-flow-workshop/role
    case "$RET" in
        main|主电脑) role=main ;;
        *) role=secondary ;;
    esac
    install -d -m 0755 "$dir"
    echo "$role" > "$dir/role"
    db_stop
fi
"""


def files(src):
    for path in src.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(src)
        if rel.parts[0] in ("bin", ".lock") or "__pycache__" in rel.parts:
            continue
        if path.suffix.lower() in (".pyc", ".exe", ".pyd", ".dll"):
            continue
        yield path, rel.as_posix()


def database_files(target, put):
    with tarfile.open(database_archive(target)) as archive:
        put("postgres/LICENSE.md", archive.extractfile("package/LICENSE.md").read())
        for entry in archive:
            if not entry.isfile() or not entry.name.startswith("package/native/"):
                continue
            name = PurePosixPath(entry.name).relative_to("package/native")
            if ".." in name.parts or name.parts[0] not in ("bin", "lib", "share") or name.suffix == ".a":
                continue
            put("postgres/" + name.as_posix(), archive.extractfile(entry).read(),
                0o755 if name.parts[0] == "bin" else 0o644)
        for link in json.load(archive.extractfile("package/native/pg-symlinks.json")):
            source, dest = (PurePosixPath(link[key]).relative_to("native/lib") for key in ("source", "target"))
            if len(source.parts) != 1 or len(dest.parts) != 1 or ".." in (source.name, dest.name):
                raise ValueError("Invalid PostgreSQL library link")
            archive.getmember("package/native/lib/" + source.name)
            put("postgres/lib/" + dest.name, source.name.encode(), 0o777, True)


def payload(target, put):
    database_files(target, put)
    root = CACHE / target
    archive = root / "python.tar.gz"
    if hashlib.sha256(archive.read_bytes()).hexdigest() != TARGETS[target][1]:
        raise RuntimeError("Invalid CPython archive")
    with tarfile.open(archive) as runtime:
        for item in runtime:
            if item.name.startswith(("python/share/terminfo/", "python/include/", SITE + "/")):
                continue
            if item.name.startswith("python/bin/") and item.name != "python/bin/python3.11":
                continue
            if item.isfile():
                put(item.name, runtime.extractfile(item).read(), item.mode & 0o777)
            elif item.issym():
                put(item.name, item.linkname.encode(), 0o777, True)
    for path, rel in files(root / "site"):
        if rel.startswith(("PySide6/Qt/qml/", "PySide6/Qt/metatypes/", "PySide6/include/")):
            continue
        if rel.startswith("PySide6/Qt/translations/") and not rel.endswith("zh_CN.qm"):
            continue
        put(SITE + "/" + rel, path.read_bytes())
    # Reuse only the platform-independent packages and bundled model weights.
    pure = ROOT / ".venv" / "Lib" / "site-packages"
    for name in PURE:
        dist, = pure.glob(name + "-*.dist-info")
        for folder in (pure / name, dist):
            if not folder.is_dir():
                raise FileNotFoundError(folder)
            for path, rel in files(folder):
                if rel == "direct_url.json":
                    continue
                if path.suffix in (".so", ".dylib"):
                    raise RuntimeError("Unexpected native binary in " + name)
                put(SITE + "/" + folder.name + "/" + rel, path.read_bytes())
    for name in SOURCES:
        put("workshop/" + name, (ROOT / name).read_bytes())
    for name in ("app_icon.ico", "app_icon.png", "spin_up.svg", "spin_down.svg"):
        put("workshop/assets/" + name, (ROOT / "assets" / name).read_bytes())


def make_mac(target):
    from PIL import Image

    arch = "AppleSilicon" if target == "mac-arm64" else "Intel"
    out = OUT / f"桌面流程工坊_macOS_{arch}_{APP_VERSION}.app.zip"
    info = dict(CFBundleExecutable="DesktopFlowWorkshop", CFBundleName="桌面流程工坊",
                CFBundleDisplayName="桌面流程工坊", CFBundleIdentifier="local.desktopflow.workshop",
                CFBundlePackageType="APPL", CFBundleShortVersionString=APP_VERSION,
                CFBundleVersion=APP_VERSION, LSMinimumSystemVersion="13.0", NSHighResolutionCapable=True,
                CFBundleIconFile="Workshop.icns",
                NSLocalNetworkUsageDescription="搜索并连接局域网内的桌面流程工坊主电脑。",
                NSScreenCaptureUsageDescription="截取用户选择的区域并识别文字和图片。")
    icon = io.BytesIO()
    with Image.open(ROOT / "assets" / "app_icon.png") as image:
        image.save(icon, "ICNS")
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=4) as package:
        def put(name, data, mode=0o644, symlink=False):
            entry = zipfile.ZipInfo("桌面流程工坊.app/Contents/" + name, time.localtime()[:6])
            entry.create_system = 3
            entry.external_attr = ((stat.S_IFLNK if symlink else stat.S_IFREG) | mode) << 16
            package.writestr(entry, data, zipfile.ZIP_DEFLATED, compresslevel=4)
        put("Info.plist", plistlib.dumps(info))
        put("Resources/Workshop.icns", icon.getvalue())
        put("MacOS/DesktopFlowWorkshop", MAC.read_bytes(), 0o755)
        put("Resources/workshop/mac_check.py", Path(__file__).with_name("mac_check.py").read_bytes())
        payload(target, lambda name, *args: put("Resources/" + name, *args))
    return out


def tar_put(tar, name, data, mode=0o644, symlink=False):
    # dpkg 展开全新目录时，父目录须先于其下的文件出现。
    for directory in reversed(PurePosixPath(name).parents):
        if directory == PurePosixPath(".") or directory in tar.workshop_dirs:
            continue
        parent = tarfile.TarInfo("./" + directory.as_posix())
        parent.type, parent.mode, parent.mtime = tarfile.DIRTYPE, 0o755, int(time.time())
        parent.uname = parent.gname = "root"
        tar.addfile(parent)
        tar.workshop_dirs.add(directory)
    entry = tarfile.TarInfo("./" + name)
    entry.mtime, entry.mode = int(time.time()), mode
    entry.uname = entry.gname = "root"
    if symlink:
        entry.type, entry.linkname = tarfile.SYMTYPE, data.decode()
    else:
        entry.size = len(data)
    tar.addfile(entry, io.BytesIO(data))


def make_deb(target):
    out = OUT / f"桌面流程工坊_Linux_amd64_{APP_VERSION}.deb"
    folder = CACHE / target
    data = folder / "data.tar.gz"
    control = folder / "control.tar.gz"
    installed = 0
    with tarfile.open(data, "w:gz", format=tarfile.GNU_FORMAT, compresslevel=4) as tar:
        tar.workshop_dirs = set()
        def put(name, blob, mode=0o644, symlink=False):
            nonlocal installed
            installed += (len(blob) + 1023) // 1024
            tar_put(tar, "opt/desktop-flow-workshop/" + name, blob, mode, symlink)
        payload(target, put)
        tar_put(tar, "usr/bin/desktop-flow-workshop", LINUX.encode(), 0o755)
        tar_put(tar, "usr/share/applications/desktop-flow-workshop.desktop", DESKTOP.encode())
        tar_put(tar, "usr/share/pixmaps/desktop-flow-workshop.png", (ROOT / "assets/app_icon.png").read_bytes())
    description = (f"Package: desktop-flow-workshop\nVersion: {APP_VERSION}\nArchitecture: amd64\n"
                   f"Maintainer: Desktop Flow Workshop <workshop@localhost>\nInstalled-Size: {installed}\n"
                   f"Section: utils\nPriority: optional\nDepends: {DEPENDS}\nRecommends: fonts-noto-cjk\n"
                   "Description: Desktop Flow Workshop for X11 desktops\n")
    with tarfile.open(control, "w:gz", format=tarfile.GNU_FORMAT) as tar:
        tar.workshop_dirs = set()
        tar_put(tar, "control", description.encode())
        tar_put(tar, "templates", TEMPLATES.encode())
        tar_put(tar, "config", CONFIG.encode(), 0o755)
        tar_put(tar, "postinst", POSTINST.encode(), 0o755)
    with out.open("wb") as package:
        package.write(b"!<arch>\n")
        for name, source in [("debian-binary", io.BytesIO(b"2.0\n")), (control.name, control.open("rb")),
                             (data.name, data.open("rb"))]:
            with source:
                size = source.seek(0, os.SEEK_END)
                source.seek(0)
                header = f"{name:<16}{int(time.time()):<12}{0:<6}{0:<6}{'100644':<8}{size:<10}`\n".encode()
                assert len(header) == 60
                package.write(header)
                shutil.copyfileobj(source, package)
                if size % 2:
                    package.write(b"\n")
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", choices=TARGETS)
    target = parser.parse_args().target
    OUT.mkdir(exist_ok=True, parents=True)
    print(make_deb(target) if target.startswith("linux") else make_mac(target))
