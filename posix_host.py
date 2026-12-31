"""Linux/macOS 专用 PostgreSQL 与协同服务。数据库只允许本机用户通过私有套接字连接。"""
from __future__ import annotations

import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from collaboration import (Coordinator, PostgresTaskStore, SERVICE_PORT, certificate_fingerprint,
                           ensure_tls_certificate)

PG_BIN = Path(__file__).resolve().parents[1] / "postgres" / "bin"
PG_PORT = 55432


def support_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/DesktopFlowWorkshop"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "DesktopFlowWorkshop"


def write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    Path(stream.name).replace(path)


def pg_command(tool: str, *args: object, timeout: int = 60) -> int:
    binary = PG_BIN / tool
    if not binary.is_file():
        raise RuntimeError("安装包不完整，缺少内置 PostgreSQL 组件。")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update(LC_ALL="C", LANG="C")
    if sys.platform == "linux":
        env["LD_LIBRARY_PATH"] = str(PG_BIN.parent / "lib")
    run = subprocess.run([str(binary), *map(str, args)], stdin=subprocess.DEVNULL, capture_output=True,
                         timeout=timeout, env=env)
    if run.returncode and not (tool == "pg_ctl" and "status" in args and run.returncode == 3):
        detail = run.stderr.decode(errors="replace").strip()[-300:]
        raise RuntimeError(f"内置数据库 {tool} 执行失败（{run.returncode}） {detail}")
    return run.returncode


def connection_string(directory: Path) -> str:
    from psycopg.conninfo import make_conninfo

    return make_conninfo(host=str(directory), port=PG_PORT, dbname="desktop_flow",
                         user="desktop_flow", connect_timeout=5)


def read_host(directory: Path) -> dict:
    path = directory / "coordinator.json"
    version = directory / "data/PG_VERSION"
    if not path.is_file() or not version.is_file():
        raise RuntimeError("现有主机配置或数据库缺失，已阻止重新初始化。请恢复原主机数据。")
    config = json.loads(path.read_text(encoding="utf-8"))
    if version.read_text().strip() != "16":
        raise RuntimeError("现有数据库版本不兼容，已保留原数据库。")
    if (not config.get("admin_token") or config.get("dsn") != connection_string(directory)
            or not (directory / "coordinator.key").is_file()
            or not (directory / "coordinator.crt").is_file()
            or certificate_fingerprint(directory / "coordinator.crt") != config.get("fingerprint")):
        raise RuntimeError("主机路径或证书与原配置不一致。请核对原安装账户及主机文件。")
    return config


def prepare_host(directory: Path, port: int = SERVICE_PORT) -> dict:
    """第一次初始化完成后整体移入正式位置。已有目录只校验，绝不重新建库。"""
    if directory.exists():
        return read_host(directory)
    import pwd

    login = pwd.getpwuid(os.getuid()).pw_name
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", login):
        raise RuntimeError("当前登录用户名不适用于本地数据库身份验证。")
    if len(os.fsencode(directory / f".s.PGSQL.{PG_PORT}")) >= 104 or any(c in str(directory) for c in "\r\n,'\\"):
        raise RuntimeError("数据库目录过长或包含不支持的字符，请检查用户主目录。")
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent, prefix=".setup-") as temporary:
        staging = Path(temporary) / "host"
        staging.mkdir(mode=0o700)
        data = staging / "data"
        pg_command("initdb", "-D", data, "-U", "workshop_admin", "--locale=C", "--encoding=UTF8",
                   "--auth-local=peer", "--auth-host=reject", "--no-instructions", timeout=120)
        (data / "pg_ident.conf").write_text(
            f"workshop {login} workshop_admin\nworkshop {login} desktop_flow\n", encoding="utf-8")
        (data / "pg_hba.conf").write_text(
            "local postgres workshop_admin peer map=workshop\n"
            "local desktop_flow desktop_flow peer map=workshop\n", encoding="utf-8")
        with (data / "postgresql.conf").open("a", encoding="utf-8") as handle:
            handle.write(f"\nlisten_addresses = ''\nport = {PG_PORT}\nunix_socket_directories = '{directory}'\n"
                         "unix_socket_permissions = 0700\nshared_buffers = '32MB'\nmax_connections = 40\n")
        _, _, pin = ensure_tls_certificate(staging, "desktop-flow.local")
        config = dict(admin_token=secrets.token_urlsafe(32), port=port, data_dir=str(directory),
                      fingerprint=pin, dsn=connection_string(directory))
        write_private(staging / "coordinator.json", json.dumps(config).encode())
        (staging / "initializing").touch()
        staging.rename(directory)
    return read_host(directory)


def initialize_database(directory: Path) -> None:
    import psycopg

    marker = directory / "initializing"
    if not marker.exists():
        return
    with psycopg.connect(host=str(directory), port=PG_PORT, dbname="postgres", user="workshop_admin",
                         autocommit=True, connect_timeout=5) as connection:
        if not connection.execute("SELECT 1 FROM pg_roles WHERE rolname='desktop_flow'").fetchone():
            connection.execute("CREATE ROLE desktop_flow LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE")
        if not connection.execute("SELECT 1 FROM pg_database WHERE datname='desktop_flow'").fetchone():
            connection.execute("CREATE DATABASE desktop_flow OWNER desktop_flow")
    PostgresTaskStore(connection_string(directory)).initialize()
    marker.rename(directory / "initialized")


def serve(directory: Path, bind: str = "0.0.0.0") -> None:
    import fcntl

    config = read_host(directory)
    data = directory / "data"
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with (directory / "service.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if pg_command("pg_ctl", "-D", data, "status") == 3:
            pg_command("pg_ctl", "-D", data, "-l", directory / "postgres.log", "-w", "-t", 40, "start")
        coordinator = None
        try:
            initialize_database(directory)
            coordinator = Coordinator(PostgresTaskStore(config["dsn"]), directory, int(config["port"]),
                                      socket.gethostname(), config["admin_token"])
            coordinator.start(host=bind)
            while not stop.wait(15):
                if pg_command("pg_ctl", "-D", data, "status") != 0:
                    raise RuntimeError("内置数据库异常停止。")
        finally:
            if coordinator and coordinator.http_thread:
                coordinator.stop()
            if pg_command("pg_ctl", "-D", data, "status") == 0:
                pg_command("pg_ctl", "-D", data, "-m", "fast", "-w", "-t", 40, "stop")


if __name__ == "__main__":
    os.umask(0o077)
    serve(support_dir() / "host")
