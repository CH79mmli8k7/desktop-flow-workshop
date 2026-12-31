import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet
import collaboration
import platform_support
from core import default_step, new_project, parse_hotkey, resolve_project_path, validate_project
from executor import WorkflowExecutor
from test_core import FakeBackend, FakeClipboard


class PlatformTests(unittest.TestCase):
    def test_one_project_uses_local_launch_paths_without_changing_version(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ["a.exe", "linux-app", "Example.app"]:
                (root / name).touch()
            step = dict(default_step("launch_app"), application_path="a.exe", arguments="windows",
                        application_path_linux="linux-app", arguments_linux="linux",
                        application_path_macos="Example.app", arguments_macos="mac")
            project = new_project()
            project["steps"] = [step]
            before = collaboration.workflow_fingerprint(project)
            for platform, name, args in [("win32", "a.exe", "windows"), ("linux", "linux-app", "linux"),
                                         ("darwin", "Example.app", "mac")]:
                with patch.object(sys, "platform", platform), patch("platform_support.launch_native") as launch:
                    self.assertEqual(validate_project(project, root), [])
                    WorkflowExecutor(root, project, backend=FakeBackend())._launch_application(step, {})
                    launch.assert_called_once_with(root / name, args, root)
                    self.assertEqual(collaboration.workflow_fingerprint(project), before)

    def test_posix_arguments_are_not_shell_commands(self):
        program = Path("my app").resolve()
        with patch.object(sys, "platform", "linux"), patch.object(Path, "is_file", return_value=True), \
                patch.object(os, "access", return_value=True), patch("platform_support.subprocess.Popen") as launch:
            platform_support.launch_native(program, '--name "测试 文本"', program.parent)
            launch.assert_called_once_with([str(program), "--name", "测试 文本"], cwd=program.parent, start_new_session=True)
            self.assertEqual(resolve_project_path(program.parent, r"assets\test.png"), program.parent / "assets/test.png")
        with patch.object(sys, "platform", "darwin"), patch("platform_support.subprocess.run") as run:
            platform_support.launch_native(Path("Example.app"), '--profile "工作 目录"', program.parent)
            self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "-a", "Example.app", "--args", "--profile", "工作 目录"])

    def test_mac_text_uses_command_and_restores_clipboard(self):
        backend, clipboard = FakeBackend(), FakeClipboard()
        with patch.object(sys, "platform", "darwin"):
            step = dict(default_step("text"), clear_first=True, text="中文")
            WorkflowExecutor(Path.cwd(), new_project(), backend=backend, clipboard=clipboard)._type_text(step, {})
            self.assertEqual(parse_hotkey("cmd+v"), ["command", "v"])
        self.assertIn(("hotkey", "command", "a"), backend.calls)
        self.assertIn(("hotkey", "command", "v"), backend.calls)
        self.assertEqual(clipboard.value, "原内容")

    def test_wayland_fails_before_keyboard_automation(self):
        with patch.object(sys, "platform", "linux"), patch.dict(os.environ, DISPLAY=":0", XDG_SESSION_TYPE="wayland"):
            with self.assertRaisesRegex(RuntimeError, "X11"):
                platform_support.desktop_check()

    def test_credentials_roundtrip_and_no_unprotected_fallback(self):
        self.addCleanup(collaboration._credential_cipher.cache_clear)
        for platform, backend in [("darwin", "macOS"), ("linux", "SecretService")]:
            collaboration._credential_cipher.cache_clear()
            ring = Mock()
            ring.get_password.return_value = Fernet.generate_key().decode("ascii")
            module = types.SimpleNamespace(Keyring=lambda: ring)
            with patch.object(sys, "platform", platform), patch.dict(sys.modules, {"keyring.backends." + backend: module}):
                protected = collaboration.protect_secret("sample")
                self.assertTrue(protected.startswith("vault:"))
                self.assertEqual(collaboration.unprotect_secret(protected), "sample")
                collaboration._credential_cipher.cache_clear()
                ring.get_password.side_effect = RuntimeError("locked")
                with self.assertRaises(collaboration.CollaborationError):
                    collaboration.protect_secret("sample")
