from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from coordinator_service import load_config
from collaboration import Coordinator, CoordinatorClient, MemoryTaskStore


class InstallerTests(unittest.TestCase):
    def run_upgrade(self, root, role, pin="", check=False, succeeds=True):
        script = Path(__file__).parent / "installer" / "upgrade.ps1"
        env = dict(os.environ, PROGRAMDATA=str(root / "machine"), LOCALAPPDATA=str(root / "user"),
                   TEST_PIN=pin, TEST_ROLE=role, TEST_SCRIPT=str(script), TEST_ROOT=str(root))
        command = r"""
            $ErrorActionPreference = 'Stop'
            if ($env:PROGRAMDATA -ne "$env:TEST_ROOT\machine" -or $env:LOCALAPPDATA -ne "$env:TEST_ROOT\user") { throw 'Invalid test paths' }
            function Get-ItemProperty { [pscustomobject]@{role=$env:TEST_ROLE;fingerprint=$env:TEST_PIN} }
            & $env:TEST_SCRIPT -Role $env:TEST_ROLE -Upgrade
        """
        if check:
            command = command.rstrip() + " -CheckOnly"
        result = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                                env=env, capture_output=True, timeout=25)
        self.assertEqual(result.returncode == 0, succeeds, result.stderr.decode("utf-8", "replace"))

    def test_legacy_service_reuses_pairing_and_published_projects_on_repeat_upgrade(self):
        with tempfile.TemporaryDirectory() as temp, patch("collaboration.DiscoveryResponder.start"):
            root = Path(temp)
            machine = root / "machine/DesktopFlowWorkshop"
            machine.mkdir(parents=True)
            legacy = root / "user/DesktopFlowWorkshop/coordinator"
            config = machine / "coordinator.json"
            config.write_text(json.dumps({"dsn": "sample", "admin_token": "sample", "data_dir": str(machine)}),
                              encoding="utf-8-sig")
            original = config.read_bytes()
            store = MemoryTaskStore()
            before = Coordinator(store, legacy, port=0)
            before.start(host="127.0.0.1")
            try:
                client = CoordinatorClient("127.0.0.1", before.port, before.fingerprint)
                client.pair(before.new_pairing_code(), "测试副电脑")
                (legacy / "projects/demo.json").write_text('{"id":"demo"}', encoding="utf-8")
                (legacy / "projects/demo.zip").write_bytes(b"sample")
            finally:
                before.stop()
            self.run_upgrade(root, "Main", "00" * 32, succeeds=False)
            self.run_upgrade(root, "Main", before.fingerprint, check=True)
            self.assertFalse((machine / "coordinator.key").exists())
            self.run_upgrade(root, "Main", before.fingerprint)
            self.run_upgrade(root, "Main", before.fingerprint)
            self.assertEqual(original, config.read_bytes())
            for name in ["coordinator.crt", "coordinator.key", "projects/demo.json", "projects/demo.zip"]:
                self.assertTrue((legacy / name).read_bytes() == (machine / name).read_bytes())
            after = Coordinator(store, machine, port=0)
            after.start(host="127.0.0.1")
            try:
                client.port = after.port
                self.assertEqual(client.list_projects(), [{"id": "demo"}])
                self.assertEqual(len(store.list_workers()), 1)
            finally:
                after.stop()

    def test_secondary_and_missing_configuration_do_not_initialize_database(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            machine = root / "machine/DesktopFlowWorkshop"
            machine.mkdir(parents=True)
            role = machine / "installation.json"
            role.write_text('{"role":"secondary"}', encoding="utf-8-sig")
            self.run_upgrade(root, "Secondary")
            self.run_upgrade(root, "Main", succeeds=False)
            self.assertEqual(list(machine.iterdir()), [role])
            role.write_text('{"role":"main"}', encoding="utf-8-sig")
            cluster = machine / "PostgreSQLData"
            cluster.mkdir()
            (cluster / "PG_VERSION").write_text("16")
            self.run_upgrade(root, "Main", succeeds=False)
            self.assertFalse((machine / "coordinator.json").exists())
            self.assertEqual((cluster / "PG_VERSION").read_text(), "16")

    def test_upgraded_secondary_reopens_encrypted_pairing_and_preserves_outbox(self):
        from app import MainWindow, QSettings

        with tempfile.TemporaryDirectory() as temp, patch("collaboration.DiscoveryResponder.start"):
            root = Path(temp)
            machine = root / "machine/DesktopFlowWorkshop"
            machine.mkdir(parents=True)
            (machine / "installation.json").write_text('{"role":"secondary"}', encoding="utf-8-sig")
            profile = root / "user/DesktopFlowWorkshop"
            profile.mkdir(parents=True)
            outbox = profile / "pending_results.outbox"
            outbox.write_bytes(b"unsent")
            path = str(profile / "test.ini")
            store = MemoryTaskStore()
            server = Coordinator(store, root / "host", port=0)
            server.start(host="127.0.0.1")
            try:
                before = SimpleNamespace(settings=QSettings(path, QSettings.Format.IniFormat))
                address = {"address": "127.0.0.1", "port": server.port, "fingerprint": server.fingerprint}
                MainWindow.pair_secondary(before, address, server.new_pairing_code(), "测试副电脑")
                original = Path(path).read_bytes()
                self.run_upgrade(root, "Secondary", server.fingerprint, check=True)
                self.run_upgrade(root, "Secondary", server.fingerprint)
                with patch.dict(os.environ, PROGRAMDATA=str(root / "machine"), LOCALAPPDATA=str(root / "user")):
                    after = SimpleNamespace(settings=QSettings(path, QSettings.Format.IniFormat))
                    MainWindow._adopt_installed_main_config(after)
                    MainWindow.collaboration_client(after).stats()
                    after.settings.sync()
                self.assertEqual(len(store.list_workers()), 1)
                self.assertTrue(Path(path).read_bytes() == original)
                self.assertEqual(outbox.read_bytes(), b"unsent")
            finally:
                server.stop()

    def test_coordinator_accepts_windows_powershell_utf8_config(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "coordinator.json"
            for encoding in ("utf-8-sig", "utf-8"):
                path.write_text('{"dsn":"sample","admin_token":"sample","port":39842}', encoding=encoding)
                self.assertEqual(load_config(path)["port"], 39842)

    def test_empty_database_query_result_is_not_null(self) -> None:
        script = Path(__file__).parent / "installer" / "setup.ps1"
        self.assertGreaterEqual(script.read_text(encoding="utf-8-sig").count("| Out-String).Trim()"), 2)
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "$value=((& cmd.exe /c 'exit 0') | Out-String).Trim(); if($null -eq $value){exit 1}",
            ],
            check=False,
        )
        self.assertEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
