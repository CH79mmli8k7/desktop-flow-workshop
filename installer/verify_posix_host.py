"""Run as a regular user with the app's Python. Only a temporary DB and loopback TLS are used."""
from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

SERVER = """
import sys
from pathlib import Path
from unittest.mock import patch
from posix_host import serve
with patch("collaboration.DiscoveryResponder.start"):
    serve(Path(sys.argv[1]), "127.0.0.1")
"""


def check(workshop: Path) -> None:
    if sys.platform not in ("linux", "darwin") or os.getuid() == 0:
        raise RuntimeError("请使用 Linux 或 macOS 普通账户执行检查。")
    if not (workshop / "posix_host.py").is_file():
        raise RuntimeError("请传入解包后的 workshop 目录。")
    sys.path.insert(0, str(workshop))
    from collaboration import CoordinatorClient, PostgresTaskStore
    from posix_host import prepare_host, read_host

    with tempfile.TemporaryDirectory(prefix="flow-", dir="/tmp") as temp:
        host = Path(temp) / "workshop test" / "host"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cfg = prepare_host(host, port)
        db = PostgresTaskStore(cfg["dsn"])
        admin = CoordinatorClient("127.0.0.1", port, cfg["fingerprint"], admin_token=cfg["admin_token"])
        client = CoordinatorClient("127.0.0.1", port, cfg["fingerprint"])
        print("PostgreSQL cluster initialized", flush=True)
        for cycle in (1, 2):
            assert read_host(host) == cfg
            proc = subprocess.Popen([sys.executable, "-E", "-s", "-B", "-c", SERVER, str(host)],
                                    cwd=workshop, stdin=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 80
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        raise RuntimeError("临时协同服务启动失败")
                    try:
                        admin.list_workers()
                    except Exception:
                        time.sleep(0.4)
                    else:
                        break
                else:
                    raise RuntimeError("临时协同服务启动超时")
                with db._connect() as conn:
                    assert conn.execute("SHOW listen_addresses").fetchone()["listen_addresses"] == ""
                    assert conn.execute("SELECT current_user").fetchone()["current_user"] == "desktop_flow"
                if cycle == 1:
                    admin.create_main_worker("本机测试")
                    client.pair(admin.new_pairing_code(), "副电脑测试")
                    rows = [{"payload": {"编号": str(i)}, "source_row": i + 2} for i in range(2)]
                    batch = db.import_rows("测试批次", "smoke", ["编号"], rows)["batch_id"]
                    first, second = admin.claim(batch, "smoke"), client.claim(batch, "smoke")
                    assert first and second and first["id"] != second["id"]
                    assert not admin.claim(batch, "smoke")
                    admin.finish(first["id"], first["claim_token"], "completed", {"状态": "甲"})
                    client.finish(second["id"], second["claim_token"], "completed", {"状态": "乙"})
                    print("TLS pairing, main + secondary distinct claims and writeback OK", flush=True)
                else:
                    assert len(admin.list_workers()) == 2 and client.stats(batch)["completed"] == 2
                    assert [r["result"]["状态"] for r in db.export_rows(batch)] == ["甲", "乙"]
                    assert not client.claim(batch, "smoke")
                    print("Restart: certificate, pairing, data and no double claims OK", flush=True)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=70)
            if proc.returncode != 0 or (host / "data/postmaster.pid").exists():
                raise RuntimeError("临时服务未正常退出")
        print("POSIX_HOST_OK", flush=True)


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve())
