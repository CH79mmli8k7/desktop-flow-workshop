"""Read-only archive checks plus a localhost client interoperability test."""
import hashlib
import io
import json
import plistlib
import struct
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from unittest.mock import patch

from build_cross import APP_VERSION, CONFIG, LINUX, MAC, OUT, POSTINST, ROOT, SITE, SOURCES, TEMPLATES
from collaboration import (Coordinator, CoordinatorClient, MemoryTaskStore, create_project_package,
                           workflow_fingerprint)
from core import default_step, new_project, save_project


def check_native(name, data, arch):
    if arch == "linux":
        assert data[:4] == b"\x7fELF" and int.from_bytes(data[18:20], "little") == 62, name
        return
    target = 0x0100000C if arch == "AppleSilicon" else 0x01000007
    if data[:4] == b"\xca\xfe\xba\xbe":
        count = struct.unpack_from(">I", data, 4)[0]
        assert target in [struct.unpack_from(">I", data, 8 + i * 20)[0] for i in range(count)], name
    else:
        assert data[:4] == b"\xcf\xfa\xed\xfe" and struct.unpack_from("<I", data, 4)[0] == target, name


def inspect_package(arch, items, folder):
    seen = set()
    pg_tools = {"postgres/bin/" + binary for binary in ("postgres", "pg_ctl", "initdb")}
    folder.mkdir()
    for name, data, mode in items:
        assert name not in seen and ".." not in PurePosixPath(name).parts, name
        seen.add(name)
        if name == "workshop/mac_check.py" and arch != "linux":
            assert data == (ROOT / "installer/mac_check.py").read_bytes()
        elif name.startswith("workshop/") and name.endswith(".py"):
            relative = name.split("/")[1]
            assert relative in SOURCES and data == (ROOT / relative).read_bytes(), name
            (folder / relative).write_bytes(data)
        if name in pg_tools:
            check_native(name, data, arch)
        if name == "python/bin/python3.11" or name in pg_tools:
            assert mode & 0o111
        if name.endswith((".so", ".dylib", "/python3.11", "/QtCore", "/QtWidgets", "/QtGui")):
            check_native(name, data, arch)
        assert not name.endswith((".pyd", ".exe", ".dll")), name
    required = {"python/bin/python3.11", "workshop/assets/app_icon.ico"}
    if arch != "linux":
        required.add("workshop/mac_check.py")
    required.update(pg_tools | {"postgres/share/postgresql/postgres.bki", "postgres/LICENSE.md"})
    required.update("workshop/" + name for name in SOURCES)
    required.update(SITE + "/" + p for p in (
        "PySide6/QtWidgets.abi3.so", "pyautogui/__init__.py", "pynput/__init__.py",
        "keyring/__init__.py", "cv2/cv2.abi3.so", "openpyxl/__init__.py", "onnxruntime/__init__.py",
        "rapidocr_onnxruntime/models/ch_PP-OCRv4_det_infer.onnx",
        "rapidocr_onnxruntime/models/ch_PP-OCRv4_rec_infer.onnx",
        "rapidocr_onnxruntime/models/ch_ppocr_mobile_v2.0_cls_infer.onnx",
        "PySide6/Qt/plugins/platforms/" + ("libqxcb.so" if arch == "linux" else "libqcocoa.dylib"),
    ))
    assert not required - seen, required - seen
    print(arch, len(seen), "files checked", flush=True)


def mac_items(arch, archive_path=None):
    if archive_path is None:
        base = f"桌面流程工坊_macOS_{arch}_{APP_VERSION}"
        paths = [OUT / (base + suffix) for suffix in (".app.zip", "_原生修复版.app.zip")]
        archive_path = max((p for p in paths if p.exists()), key=lambda p: p.stat().st_mtime)
    with zipfile.ZipFile(archive_path) as package:
        root = "桌面流程工坊.app/Contents/"
        info = plistlib.loads(package.read(root + "Info.plist"))
        assert info["CFBundleVersion"] == APP_VERSION
        launcher = root + "MacOS/" + info["CFBundleExecutable"]
        assert package.getinfo(launcher).external_attr >> 16 & 0o111
        data = package.read(launcher)
        check_native(launcher, data, arch)
        resources = root + "_CodeSignature/CodeResources"
        manifest = None
        if resources in package.namelist():
            manifest = plistlib.loads(package.read(resources))["files2"]
        else:
            assert data == MAC.read_bytes()
        for item in package.infolist():
            if item.filename.startswith(root + "Resources/"):
                contents = package.read(item)
                if manifest is not None:
                    expected = manifest.pop(item.filename[len(root):])
                    if "symlink" in expected:
                        assert contents == expected["symlink"].encode(), item.filename
                    else:
                        assert hashlib.sha256(contents).digest() == expected["hash2"], item.filename
                yield item.filename[len(root + "Resources/"):], contents, item.external_attr >> 16
        assert not manifest, "签名清单中的资源缺失"


def deb_items():
    with (OUT / f"桌面流程工坊_Linux_amd64_{APP_VERSION}.deb").open("rb") as package:
        assert package.read(8) == b"!<arch>\n"
        for name in ("debian-binary", "control.tar.gz", "data.tar.gz"):
            header = package.read(60)
            assert header[:16].strip() == name.encode()
            size = int(header[48:58])
            if name == "debian-binary":
                assert package.read(size) == b"2.0\n"
            elif name.startswith("control"):
                with tarfile.open(fileobj=io.BytesIO(package.read(size))) as control:
                    text = control.extractfile("./control").read().decode()
                    assert "Architecture: amd64" in text and f"Version: {APP_VERSION}" in text
                    for file, expected in (("config", CONFIG), ("postinst", POSTINST), ("templates", TEMPLATES)):
                        member = control.getmember("./" + file)
                        assert control.extractfile(member).read() == expected.encode()
                        assert file == "templates" or member.mode & 0o111
            else:
                with tarfile.open(fileobj=package, mode="r|gz") as tar:
                    launcher = False
                    dirs = {"."}
                    files = set()
                    for item in tar:
                        path = PurePosixPath(item.name)
                        assert not path.is_absolute() and ".." not in path.parts
                        assert str(path.parent) in dirs, item.name
                        if item.isdir():
                            dirs.add(str(path))
                        elif item.issym() and "postgres" in path.parts:
                            assert PurePosixPath(item.linkname).name == item.linkname
                            assert str(path.parent / item.linkname) in files, item.name
                        elif item.isfile():
                            files.add(str(path))
                            data = tar.extractfile(item).read()
                            if str(path) == "usr/bin/desktop-flow-workshop":
                                assert item.mode & 0o111 and data == LINUX.encode()
                                launcher = True
                            if path.parts[:2] == ("opt", "desktop-flow-workshop"):
                                yield "/".join(path.parts[2:]), data, item.mode
                    assert launcher
            if size % 2:
                package.read(1)


CLIENT = """
import json, sys
from pathlib import Path
from collaboration import CoordinatorClient, extract_project_package, workflow_fingerprint
from core import load_project
params = json.load(sys.stdin)
c = CoordinatorClient('127.0.0.1', params['port'], params['pin'], params['worker'], params['token'])
p = c.list_projects()[0]
c.download_project(p['id'], 'project.zip')
extract_project_package('project.zip', 'sample', p['id'])
fp = workflow_fingerprint(load_project(Path('sample')))
row = c.claim(params['batch'], fp)
assert row is not None
c.finish(row['id'], row['claim_token'], 'completed', {'result': 'OK'})
"""


def interoperability(root):
    store = MemoryTaskStore()
    server = Coordinator(store, root / "test-host", port=0)
    with patch("collaboration.DiscoveryResponder.start"):
        server.start(host="127.0.0.1")
    try:
        admin = CoordinatorClient("127.0.0.1", server.port, server.fingerprint, admin_token=server.admin_token)
        project = new_project("跨平台测试")
        project["steps"] = [dict(default_step("loop"), source_mode="collaboration")]
        fp = workflow_fingerprint(project)
        rows = [{"payload": {"id": str(i)}, "source_row": i + 2} for i in range(3)]
        batch = store.import_rows("test", fp, ["id"], rows)["batch_id"]
        project["steps"][0]["batch_id"] = batch
        save_project(root / "source", project)
        package = create_project_package(root / "source", root / "original.zip")
        admin.publish_project(project["id"], project["name"], fp, package)
        def run(arch):
            c = CoordinatorClient("127.0.0.1", server.port, server.fingerprint)
            worker, token = c.pair(server.new_pairing_code(), arch)
            params = dict(port=server.port, pin=server.fingerprint, worker=worker, token=token, batch=batch)
            return root / arch, json.dumps(params)
        params = [run(name) for name in ("linux", "AppleSilicon", "Intel")]
        def check(inputs):
            folder, request = inputs
            subprocess.run([sys.executable, "-c", CLIENT], cwd=folder, input=request, text=True, timeout=30, check=True)
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(check, params))
        assert store.stats(batch)["completed"] == 3
        assert len({row["worker_id"] for row in store.tasks.values()}) == 3
        assert all(row["result"] == {"result": "OK"} for row in store.tasks.values())
        print("Host Python: three packaged clients, one TLS coordinator, three distinct results OK")
    finally:
        server.stop()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        for name in ("AppleSilicon", "Intel"):
            inspect_package(name, mac_items(name), root / name)
        inspect_package("linux", deb_items(), root / "linux")
        interoperability(root)
