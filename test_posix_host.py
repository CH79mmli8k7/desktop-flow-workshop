"""Linux/macOS 安装与升级，测试仅使用临时目录。"""
import json
import os
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

import posix_host as host
import posix_setup as setup
from collaboration import ensure_tls_certificate


class PosixInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings = QSettings(str(self.root / "prefs.ini"), QSettings.Format.IniFormat)

    def make_host(self):
        directory = self.root / "host"
        (directory / "data").mkdir(parents=True)
        (directory / "data/PG_VERSION").write_text("16\n")
        _, _, pin = ensure_tls_certificate(directory, "desktop-flow.local")
        data = dict(admin_token="sample", port=39842, fingerprint=pin, dsn=host.connection_string(directory))
        host.write_private(directory / "coordinator.json", json.dumps(data).encode())
        return directory

    def test_choose_role(self):
        wizard = setup.InstallDialog()
        self.assertFalse(wizard.confirm.isEnabled())
        for role in ("main", "secondary", "local"):
            getattr(wizard, role).click()
            self.assertTrue(wizard.confirm.isEnabled())
            self.assertEqual(wizard.role(), role)
        wizard.close()

    def test_secondary_never_installs_database_or_replaces_credentials(self):
        self.settings.setValue("collaboration/worker_id", "old-worker")
        self.settings.setValue("collaboration/token", "protected-example")
        with patch.object(setup, "prepare_host") as init, patch.object(setup, "ensure_service") as service:
            setup.configure_role(self.root, self.settings, "secondary")
            setup.configure_role(self.root, self.settings, "secondary")
            with self.assertRaisesRegex(RuntimeError, "角色"):
                setup.configure_role(self.root, self.settings, "main")
            init.assert_not_called()
            service.assert_not_called()
        self.assertEqual(self.settings.value("collaboration/token"), "protected-example")
        self.assertFalse((self.root / "host").exists())

    def test_upgrade_reuses_private_cluster_and_protects_credentials(self):
        directory = self.make_host()
        config = host.read_host(directory)
        self.settings.setValue("collaboration/role", "main")
        self.settings.setValue("collaboration/fingerprint", config["fingerprint"])
        with patch.object(setup, "check_credential_store"), patch.object(setup, "protect_secret", return_value="sealed"), \
                patch.object(setup, "ensure_service") as service, patch.object(host, "pg_command") as pg:
            setup.configure_role(self.root, self.settings, "main")
            service.assert_called_with(self.root, config, True)
            setup.configure_role(self.root, self.settings, "main")
            service.assert_called_with(self.root, config, False)
            pg.assert_not_called()
        self.assertEqual(self.settings.value("collaboration/admin_token"), "sealed")
        self.assertEqual(host.read_host(directory), config)
        self.assertEqual(self.settings.value("collaboration/host"), "127.0.0.1")

    def test_missing_data_or_wrong_pin_cannot_create_replacement(self):
        self.settings.setValue("collaboration/role", "main")
        with self.assertRaisesRegex(RuntimeError, "缺失"):
            setup.installation_role(self.root, self.settings)
        directory = self.make_host()
        self.settings.setValue("collaboration/fingerprint", "wrong")
        with patch.object(setup, "check_credential_store"), patch.object(setup, "ensure_service") as service:
            with self.assertRaisesRegex(RuntimeError, "证书"):
                setup.configure_role(self.root, self.settings, "main")
            service.assert_not_called()
        (directory / "coordinator.key").rename(directory / "saved.key")
        with self.assertRaisesRegex(RuntimeError, "证书"):
            host.prepare_host(directory)
        (directory / "data/PG_VERSION").write_text("17\n")
        with self.assertRaisesRegex(RuntimeError, "版本"):
            host.prepare_host(directory)

    def test_linux_and_mac_services_use_bundled_python_and_no_credentials(self):
        with patch.object(sys, "platform", "darwin"):
            path, contents = setup.service_definition(self.root)
            args = plistlib.loads(contents)
            self.assertEqual(path.parent.name, "LaunchAgents")
            self.assertEqual(args["ProgramArguments"][0], sys.executable)
            self.assertTrue(args["ProgramArguments"][-1].endswith("posix_host.py"))
            self.assertEqual(args["Umask"], 0o077)
        with patch.object(sys, "platform", "linux"), patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root)):
            path, contents = setup.service_definition(self.root)
            self.assertEqual(path.parent, self.root / "systemd/user")
            self.assertIn(b"UMask=0077", contents)
            self.assertIn(b"posix_host.py", contents)
            self.assertNotIn(b"admin_token", contents)
            self.assertNotIn(b"dsn=", contents)

    def test_reopen_healthy_host_does_not_restart(self):
        service_file = self.root / "unit"
        service_file.write_bytes(b"existing")
        with patch.object(setup, "service_definition", return_value=(service_file, b"existing")), \
                patch.object(setup, "ready", return_value=True), patch.object(setup, "_run") as run:
            setup.ensure_service(self.root, {}, False)
            run.assert_not_called()

    def test_mac_ac_power_helper_tracks_only_the_user_coordinator(self):
        from installer.mac_host_power import power_plist

        definition = plistlib.loads(power_plist())
        self.assertEqual(definition["Label"], setup.LABEL + ".ac-power")
        self.assertTrue(definition["RunAtLoad"])
        self.assertGreaterEqual(definition["StartInterval"], 10)
        shell, flag, script = definition["ProgramArguments"]
        self.assertEqual([shell, flag], ["/bin/sh", "-c"])
        self.assertIn("gui/$(/usr/bin/id -u)/" + setup.LABEL, script)
        self.assertTrue(script.endswith('exec /usr/bin/caffeinate -s -w "$pid"'))
        self.assertNotIn("sudo", script)
