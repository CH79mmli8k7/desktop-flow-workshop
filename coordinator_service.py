from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path

from collaboration import CollaborationError, Coordinator, CoordinatorClient, PostgresTaskStore, SERVICE_PORT, certificate_fingerprint


def default_config_path() -> Path:
    root = Path(os.environ.get("PROGRAMDATA", Path.home())) / "DesktopFlowWorkshop"
    return root / "coordinator.json"


def load_config(path: Path) -> dict[str, object]:
    if not path.exists():
        raise FileNotFoundError(f"协同服务配置不存在：{path}")
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if not str(config.get("dsn", "")).strip():
        raise ValueError("协同服务配置缺少数据库连接信息")
    if not str(config.get("admin_token", "")).strip():
        raise ValueError("协同服务配置缺少管理密钥")
    return config


def verify_running_service(config_path: Path) -> int:
    config = load_config(config_path)
    certificate = Path(config.get("data_dir") or config_path.parent) / "coordinator.crt"
    deadline = time.monotonic() + 30
    while True:
        try:
            client = CoordinatorClient(
                "127.0.0.1", int(config.get("port") or SERVICE_PORT), certificate_fingerprint(certificate),
                admin_token=str(config["admin_token"]),
            )
            client.list_workers()
            return 0
        except (OSError, ValueError, CollaborationError):
            if time.monotonic() >= deadline:
                raise RuntimeError("协同服务启动验证失败，请检查原证书、数据库和服务端口。") from None
            time.sleep(0.5)


def run(config_path: Path, check_only: bool = False) -> int:
    config = load_config(config_path)
    store = PostgresTaskStore(str(config["dsn"]))
    store.initialize()
    if check_only:
        print("COORDINATOR_CHECK_OK")
        return 0
    coordinator = Coordinator(
        store,
        str(config.get("data_dir") or config_path.parent),
        int(config.get("port") or SERVICE_PORT),
        str(config.get("service_name") or socket.gethostname()),
        str(config["admin_token"]),
    )
    coordinator.start()
    stopped = threading.Event()

    def stop(_signum: int, _frame: object) -> None:
        stopped.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    stopped.wait()
    coordinator.stop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="桌面流程工坊主电脑协同服务")
    parser.add_argument("--config", type=Path, default=default_config_path())
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--verify-running", action="store_true")
    arguments = parser.parse_args()
    try:
        if arguments.verify_running:
            return verify_running_service(arguments.config)
        return run(arguments.config, arguments.check)
    except Exception as exc:
        print(f"[协同服务启动失败] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
