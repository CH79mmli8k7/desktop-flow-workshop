from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtGui import QAction
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QAbstractButton, QComboBox, QDialog, QDockWidget, QLabel, QMessageBox, QPushButton, QStyle, QStyleOptionComboBox, QStyleOptionSpinBox, QTreeWidget

import app
from app import CollaborationDialog, MainWindow, ProjectSettingsDialog, RecentProjectsDialog, ScreenCaptureDialog, TemplatePreviewDialog, WorkflowTree, install_chinese_translations
from collaboration import protect_secret, unprotect_secret
from core import APP_VERSION, default_step, new_project, save_project


class UiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        install_chinese_translations(cls.app)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        settings_file = str(Path(temporary.name) / "settings.ini")
        settings_patch = patch("app.QSettings", side_effect=lambda *args: QSettings(settings_file, QSettings.Format.IniFormat))
        settings_patch.start()
        self.addCleanup(settings_patch.stop)

    def test_sidebar_recent_entry_opens_project_and_updates_workspace_heading(self) -> None:
        window = MainWindow()
        try:
            with tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary) / "月度流程"
                project = new_project("月度流程")
                project["steps"] = [default_step("click")]
                save_project(directory, project)
                window.settings.setValue("recent_projects", json.dumps([{"path": str(directory), "name": "月度流程"}]))
                window.recent_projects = window._load_recent_projects()
                window.refresh_sidebar_projects()
                window.show()
                window.sidebar_recent.setCurrentRow(0)
                QTest.keyClick(window.sidebar_recent, Qt.Key.Key_Return)
                self.assertEqual(window.project_dir, directory.resolve())
                self.assertEqual(window.workspace_title.text(), "月度流程")
                self.assertIn("1 个步骤", window.workspace_details.text())
                self.assertEqual(window.sidebar_recent.count(), 1)
        finally:
            window.close()

    def test_secondary_startup_shows_recent_projects_in_sidebar_without_modal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            settings = QSettings(str(Path(temporary) / "layout.ini"), QSettings.Format.IniFormat)
            settings.setValue("collaboration/role", "secondary")
            settings.setValue("recent_projects", json.dumps([{"path": temporary, "name": "上次打开的流程"}]))
            with patch("app.QSettings", return_value=settings):
                window = MainWindow()
            try:
                with patch.object(window, "show_recent_projects") as modal:
                    window.show_startup_dialogs()
                    modal.assert_not_called()
                window.show()
                self.assertTrue(window.sidebar_recent.isVisible())
                self.assertEqual(window.sidebar_recent.item(0).text(), "上次打开的流程")
            finally:
                window.close()

    def test_workspace_heading_accepts_a_legacy_numeric_project_name(self) -> None:
        window = MainWindow()
        try:
            with tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                project = new_project()
                project["name"] = 2026
                save_project(directory, project)
                self.assertTrue(window._open_project_directory(directory))
                self.assertEqual(window.workspace_title.text(), "2026")
        finally:
            window.close()

    def test_empty_workflow_action_reveals_step_library_and_keeps_inspector_in_context(self) -> None:
        window = MainWindow()
        try:
            window.resize(800, 540)
            window.show()
            self.app.processEvents()
            self.assertIs(self.app.focusWidget(), window.empty_flow_button)
            self.assertTrue(window.empty_flow_hint.isVisible())
            window.toolbox_dock.close()
            QTest.qWait(220)
            self.assertTrue(window.toolbox_dock.isHidden())
            QTest.mouseClick(window.empty_flow_button, Qt.MouseButton.LeftButton)
            QTest.qWait(220)
            self.assertEqual(window.sidebar_tabs.tabText(window.sidebar_tabs.currentIndex()), "步骤库")
            click = next(button for button in window.sidebar_tabs.findChildren(QPushButton) if button.text() == "鼠标点击")
            self.assertTrue(click.isVisible())
            QTest.mouseClick(click, Qt.MouseButton.LeftButton)
            self.assertFalse(window.empty_flow_hint.isVisible())
            self.assertEqual(window.inspector.context_title.text(), "鼠标点击")
            self.assertGreater(window.tree.columnWidth(0), window.tree.columnWidth(1))
        finally:
            window.dirty = False
            window.close()

    def test_compact_flow_toolbar_keeps_named_icon_commands_on_one_row(self) -> None:
        window = MainWindow()
        try:
            window.resize(800, 540)
            window.show()
            labels = {"复制", "删除所选", "撤销", "重做", "上移", "下移", "测试此步骤", "从此处运行"}
            buttons = {button.accessibleName(): button for button in window.flow_panel.findChildren(QPushButton)}
            self.assertTrue(labels <= buttons.keys())
            self.assertEqual(len({buttons[label].y() for label in labels}), 1)
            for label in labels:
                self.assertFalse(buttons[label].icon().isNull())
                self.assertEqual(buttons[label].toolTip(), label)
        finally:
            window.close()

    def test_execution_controls_fit_beside_menus_at_minimum_width(self) -> None:
        window = MainWindow()
        try:
            window.resize(window.minimumSize())
            window.show()
            self.app.processEvents()
            menu = window.menuBar()
            controls = menu.cornerWidget(Qt.Corner.TopRightCorner)
            self.assertIsNotNone(controls)
            self.assertLess(menu.actionGeometry(menu.actions()[-1]).right(), controls.x())
            for button in (window.run_btn, window.pause_btn, window.stop_btn, window.record_btn, window.validate_btn):
                self.assertTrue(button.isVisibleTo(window))
                self.assertTrue(controls.rect().contains(button.geometry()))
        finally:
            window.close()

    def test_workspace_side_panels_close_and_restore_from_view_menu(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            settings = QSettings(str(Path(temporary) / "layout.ini"), QSettings.Format.IniFormat)
            with patch("app.QSettings", return_value=settings):
                window = MainWindow()
            try:
                window.show()
                window.add_step("text")
                step = window.project["steps"][0]
                menu_action = next((item for item in window.menuBar().actions() if item.text() == "视图"), None)
                self.assertIsNotNone(menu_action)
                menu = menu_action.menu()
                actions = {action.text(): action for action in menu.actions()}
                docks = {dock.windowTitle(): dock for dock in window.findChildren(QDockWidget)}
                for title in ("操作工具箱", "当前步骤设置"):
                    with self.subTest(title=title):
                        action, dock = actions[title], docks[title]
                        self.assertTrue(action.isChecked())
                        close_button = dock.findChild(QAbstractButton, "qt_dockwidget_closebutton")
                        self.assertTrue(close_button.isVisible())
                        QTest.mouseClick(close_button, Qt.MouseButton.LeftButton)
                        QTest.qWait(300)
                        self.assertFalse(action.isChecked())
                        self.assertTrue(dock.isHidden())
                        action.trigger()
                        QTest.qWait(300)
                        self.assertTrue(action.isChecked())
                        self.assertTrue(dock.isVisible())
                self.assertIs(window.inspector.step, step)
            finally:
                window.dirty = False
                window.close()

    def test_workflow_panel_can_shrink_further(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            settings = QSettings(str(Path(temporary) / "layout.ini"), QSettings.Format.IniFormat)
            with patch("app.QSettings", return_value=settings):
                window = MainWindow()
            try:
                window.resize(800, 540)
                window.show()
                self.assertLessEqual(window.width(), 800)
                self.assertLessEqual(window.height(), 540)
                self.assertGreaterEqual(window.flow_panel.width(), 280)
                self.assertLess(window.flow_panel.width(), 430)
                before = window.flow_panel.width()
                window.toolbox_dock.close()
                window.inspector_dock.close()
                QTest.qWait(300)
                self.assertTrue(window.empty_flow_hint.isVisible())
                self.assertGreater(window.flow_panel.width(), before)
            finally:
                window.close()

    def test_workspace_remembers_layout_until_reset(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            settings_path = str(Path(temporary) / "layout.ini")
            with patch("app.QSettings", side_effect=lambda *args: QSettings(settings_path, QSettings.Format.IniFormat)):
                first = MainWindow()
                first.resize(790, 610)
                first.show()
                menu = next((item.menu() for item in first.menuBar().actions() if item.text() == "视图"), None)
                try:
                    self.assertIsNotNone(menu)
                    first.workspace.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, first.inspector_dock)
                    first.workspace.resizeDocks([first.inspector_dock], [340], Qt.Orientation.Horizontal)
                    first.toolbox_dock.close()
                    QTest.qWait(300)
                    inspector_width = first.inspector_dock.width()
                finally:
                    first.close()
                restored = MainWindow()
                try:
                    restored.show()
                    self.assertEqual(restored.size(), first.size())
                    self.assertTrue(restored.toolbox_dock.isHidden())
                    self.assertTrue(restored.inspector_dock.isVisible())
                    self.assertEqual(restored.workspace.dockWidgetArea(restored.inspector_dock), Qt.DockWidgetArea.LeftDockWidgetArea)
                    self.assertAlmostEqual(restored.inspector_dock.width(), inspector_width, delta=2)
                    view = next(action for action in restored.menuBar().actions() if action.text() == "视图")
                    next(action for action in view.menu().actions() if action.text() == "恢复默认布局").trigger()
                    self.assertTrue(restored.toolbox_dock.isVisible())
                    self.assertTrue(restored.inspector_dock.isVisible())
                    self.assertEqual(restored.workspace.dockWidgetArea(restored.inspector_dock), Qt.DockWidgetArea.RightDockWidgetArea)
                finally:
                    restored.close()

    def test_reversing_a_dock_animation_keeps_the_panel_open(self) -> None:
        window = MainWindow()
        try:
            window.show()
            dock = window.toolbox_dock
            initial_width = dock.width()
            with patch.object(dock, "_animation_duration", return_value=180):
                dock.close()
                QTest.qWait(75)
                self.assertTrue(dock.isVisible())
                self.assertLess(dock.width(), initial_width)
                dock.view_action.trigger()
                QTest.qWait(250)
            self.assertTrue(dock.isVisible())
            self.assertTrue(dock.view_action.isChecked())
            self.assertAlmostEqual(dock.width(), initial_width, delta=2)
        finally:
            window.close()

    def test_standard_dialog_buttons_are_chinese(self) -> None:
        box = QMessageBox()
        box.setStandardButtons(
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel
            | QMessageBox.StandardButton.Ok
        )
        texts = {
            button: box.button(button).text().replace("&", "")
            for button in (
                QMessageBox.StandardButton.Save,
                QMessageBox.StandardButton.Discard,
                QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Ok,
            )
        }
        self.assertEqual(texts[QMessageBox.StandardButton.Save], "保存")
        self.assertEqual(texts[QMessageBox.StandardButton.Discard], "丢弃")
        self.assertEqual(texts[QMessageBox.StandardButton.Cancel], "取消")
        self.assertEqual(texts[QMessageBox.StandardButton.Ok], "确定")

    def test_main_window_displays_current_version(self) -> None:
        window = MainWindow()
        try:
            labels = [label.text() for label in window.findChildren(QLabel)]
            self.assertIn(f"v{APP_VERSION}", labels)
            self.assertIn(f"v{APP_VERSION}", window.windowTitle())
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_f9_starts_only_in_idle_foreground_and_stops_active_workflow(self) -> None:
        window = MainWindow()
        try:
            with patch.object(window, "start_run") as start, patch.object(window, "stop_run") as stop:
                with patch.object(window, "isActiveWindow", return_value=True):
                    window.hotkeys.toggle_run.emit()
                    start.assert_called_once_with()
                    window.recording = True
                    window.hotkeys.toggle_run.emit()
                    window.recording = False
                    window.queue_active = True
                    window.hotkeys.toggle_run.emit()
                    window.queue_active = False
                with patch.object(window, "isActiveWindow", return_value=False):
                    window.hotkeys.toggle_run.emit()
                    start.assert_called_once_with()
                    stop.assert_not_called()
                    window.runner = MagicMock()
                    window.hotkeys.toggle_run.emit()
                    stop.assert_called_once_with()
        finally:
            window.runner = None
            window.recording = False
            window.close()

    def test_f9_key_repeat_emits_once_until_release(self) -> None:
        from pynput import keyboard

        with patch.object(keyboard, "Listener") as listener:
            bridge = app.HotkeyBridge()
        presses = []
        bridge.toggle_run.connect(lambda: presses.append("F9"))
        bridge.toggle_pause.connect(lambda: presses.append("F8"))
        callbacks = listener.call_args.kwargs
        callbacks["on_press"](keyboard.Key.f9)
        callbacks["on_press"](keyboard.Key.f9)
        self.assertEqual(presses, ["F9"])
        callbacks["on_release"](keyboard.Key.f9)
        callbacks["on_press"](keyboard.Key.f9)
        self.assertEqual(presses, ["F9", "F9"])
        callbacks["on_press"](keyboard.Key.f8)
        callbacks["on_press"](keyboard.Key.f8)
        self.assertEqual(presses, ["F9", "F9", "F8"])

    def test_steps_are_inserted_into_selected_loop_and_edit_the_project_model(self) -> None:
        window = MainWindow()
        try:
            self.assertFalse(window.windowIcon().isNull())
            window.add_step("loop")
            window.add_step("text")
            self.assertEqual(window.tree.topLevelItemCount(), 1)
            self.assertEqual(len(window.project["steps"][0]["children"]), 1)
            window.inspector.step["name"] = "循环内文本"
            window.on_inspector_changed()
            self.assertEqual(window.project["steps"][0]["children"][0]["name"], "循环内文本")
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_open_application_tool_is_available_and_configurable(self) -> None:
        window = MainWindow()
        try:
            toolbox_buttons = [button.text() for button in window.findChildren(QPushButton)]
            self.assertTrue(any("打开应用" in text for text in toolbox_buttons))
            window.add_step("launch_app")
            labels = [label.text() for label in window.inspector.findChildren(QLabel)]
            self.assertIn("应用程序", labels)
            self.assertIn("启动参数", labels)
            self.assertIn("工作目录", labels)
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_note_is_not_available_as_a_new_tool(self) -> None:
        window = MainWindow()
        try:
            buttons = [button.text() for button in window.findChildren(QPushButton)]
            actions = [action.text() for action in window.findChildren(QAction)]
            self.assertNotIn("＋  注释", buttons)
            self.assertNotIn("注释", actions)
            self.assertEqual(default_step("note")["type"], "note")
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_breakpoint_tool_restores_window_and_continues_after_minimize(self) -> None:
        window = MainWindow()
        try:
            toolbox_buttons = [button.text() for button in window.findChildren(QPushButton)]
            self.assertTrue(any("断点" in text for text in toolbox_buttons))
            window.add_step("breakpoint")
            step = window.project["steps"][0]
            labels = [label.text() for label in window.inspector.findChildren(QLabel)]
            self.assertTrue(any("流程运行到这里时会暂停" in text for text in labels))

            runner = MagicMock()
            window.runner = runner
            with patch.object(window, "_restore_main_window") as restore:
                window.on_run_event(
                    "breakpoint", {"step_id": step["id"], "message": "检查登录结果"}
                )

            restore.assert_called_once_with()
            self.assertTrue(window.paused)
            self.assertTrue(window.breakpoint_active)
            self.assertFalse(window.breakpoint_bar.isHidden())
            self.assertIn("继续", window.pause_btn.text())
            self.assertIn("检查登录结果", window.breakpoint_label.text())

            with patch.object(window, "showMinimized") as minimize, patch(
                "app.QTimer.singleShot", side_effect=lambda _delay, callback: callback()
            ):
                window.toggle_pause()

            minimize.assert_called_once_with()
            runner.executor.resume.assert_called_once_with()
            self.assertFalse(window.paused)
            self.assertFalse(window.breakpoint_active)
            self.assertTrue(window.breakpoint_bar.isHidden())
            window.runner = None
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_manual_pause_waits_for_current_loop_row(self) -> None:
        window = MainWindow()
        try:
            window.runner = MagicMock()

            window.toggle_pause()

            window.runner.executor.request_pause.assert_called_once_with()
            window.runner.executor.pause.assert_not_called()
            self.assertTrue(window.paused)
            self.assertEqual(window.pause_reason, "manual")
            self.assertEqual(window.status_label.text(), "已请求暂停，将在当前循环完成后暂停")

            window.toggle_pause()

            window.runner.executor.resume.assert_called_once_with()
            self.assertFalse(window.paused)
            self.assertEqual(window.pause_reason, "")
        finally:
            window.runner = None
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_schedule_windows_pause_and_resume_only_controlled_runs(self) -> None:
        window = MainWindow()
        try:
            window.project_dir = Path("D:/测试项目")
            window.project["settings"].update(
                {
                    "schedule_enabled": True,
                    "schedule_windows": [{"start": "09:00", "end": "10:00"}],
                }
            )
            window.runner = MagicMock()
            window.scheduled_run = False
            window.check_schedule(datetime(2026, 11, 8, 10, 0))
            window.runner.executor.request_pause.assert_not_called()

            window.scheduled_run = True
            window.check_schedule(datetime(2026, 11, 8, 10, 0))
            window.runner.executor.request_pause.assert_called_once_with()
            self.assertTrue(window.paused)
            self.assertEqual(window.pause_reason, "schedule")
            self.assertEqual(window.status_label.text(), "当前循环完成后暂停，等待下个运行时段")

            window.check_schedule(datetime(2026, 11, 9, 9, 1))
            window.runner.executor.resume.assert_called_once_with()
            self.assertFalse(window.paused)
            self.assertEqual(window.pause_reason, "")
            self.assertEqual(window.status_label.text(), "已进入运行时段，从下一行继续")

            window.pause_reason = "manual"
            window.paused = True
            window.runner.executor.resume.reset_mock()
            window.check_schedule(datetime(2026, 11, 9, 9, 2))
            window.runner.executor.resume.assert_not_called()
        finally:
            window.runner = None
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_schedule_never_launches_without_manual_start(self) -> None:
        window = MainWindow()
        try:
            window.project_dir = Path("D:/测试项目")
            window.project["settings"].update(
                {
                    "schedule_enabled": True,
                    "schedule_windows": [{"start": "09:00", "end": "10:00"}],
                    "schedule_time": "09:00",
                }
            )
            with patch.object(window, "_launch_runner") as launch, patch.object(
                window, "validate_flow", return_value=True
            ):
                window.check_schedule(datetime(2026, 11, 16, 9, 5))
                window.project["settings"]["schedule_windows"] = []
                window.check_schedule(datetime(2026, 11, 16, 9, 0))

            launch.assert_not_called()
            self.assertIsNone(window.runner)
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_queue_uses_its_own_schedule_and_f8_cannot_bypass_it(self) -> None:
        window = MainWindow()
        try:
            queued = new_project()
            queued["settings"].update(schedule_enabled=True, schedule_windows=[{"start": "09:00", "end": "10:00"}])
            with patch("app.RunnerThread"), patch.object(window, "_set_keep_awake", return_value=True), patch(
                "app.active_schedule_window", return_value=""
            ):
                window._launch_runner(queued, "队列项目", Path("队列"))
                window.toggle_pause()
                window.runner.executor.resume.assert_not_called()
                self.assertEqual(window.pause_reason, "schedule")
            window.check_schedule(datetime(2026, 11, 9, 9, 15))
            window.runner.executor.resume.assert_called_once()
            window.check_schedule(datetime(2026, 11, 9, 10, 0))
            self.assertEqual(window.pause_reason, "schedule")
        finally:
            window.runner = None
            window.close()

    def test_queue_start_failure_does_not_leave_controls_locked(self) -> None:
        window = MainWindow()
        try:
            project = new_project()
            project["steps"] = [default_step("wait")]
            window.queue_active = True
            window.pending_projects = [Path("测试项目")]
            with patch("app.load_project", return_value=project), patch.object(
                window, "_set_keep_awake", return_value=False
            ), patch("app.QMessageBox.critical"):
                window._start_next_queued_project()
            self.assertFalse(window.queue_active)
            self.assertIsNone(window.runner)
        finally:
            window.close()

    def test_partial_collaboration_test_cannot_complete_real_batch_rows(self) -> None:
        window = MainWindow()
        try:
            child = default_step("wait")
            loop = dict(default_step("loop"), source_mode="collaboration", batch_id="sample",
                        children=[child, default_step("hotkey")])
            window.project["steps"] = [loop]
            window.rebuild_tree(child["id"])
            with patch.object(window, "save_project", return_value=True), patch.object(
                window, "collaboration_client"
            ) as client, patch("app.QMessageBox.warning") as warn:
                window.test_selected_step()
                warn.assert_called_once()
                client.assert_not_called()
        finally:
            window.close()

    def test_from_nested_step_continues_outer_sequence(self) -> None:
        window = MainWindow()
        try:
            child, tail = default_step("wait"), default_step("hotkey")
            loop = dict(default_step("loop"), header_row=5, children=[default_step("wait"), child])
            window.project["steps"] = [loop, tail]
            selected = window._selected_run_steps(child["id"], True)
            self.assertEqual(selected[0]["children"], [child])
            self.assertEqual(selected[1:], [tail])
            self.assertEqual(window._selected_run_steps(child["id"], False)[0]["end_row"], 6)
        finally:
            window.close()

    def test_manual_run_started_outside_window_pauses_before_thread_start(self) -> None:
        window = MainWindow()
        try:
            project = window.project
            project["settings"].update(
                {
                    "schedule_enabled": True,
                    "schedule_windows": [{"start": "09:00", "end": "10:00"}],
                }
            )
            with patch("app.RunnerThread") as runner_type, patch.object(
                window, "_set_keep_awake", return_value=True
            ), patch("app.active_schedule_window", return_value=""):
                runner = runner_type.return_value
                runner.start.side_effect = lambda: self.assertTrue(
                    runner.executor.request_pause.called,
                    "线程启动前必须先申请暂停",
                )
                window._launch_runner(project, "完整流程")

            self.assertEqual(window.pause_reason, "schedule")
            self.assertTrue(window.paused)
            self.assertEqual(window.status_label.text(), "当前不在运行时段，等待进入运行时段")
        finally:
            window.runner = None
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_manual_full_run_with_windows_obeys_schedule_end(self) -> None:
        window = MainWindow()
        try:
            window.project_dir = Path("D:/测试项目")
            window.project["settings"].update(
                {
                    "schedule_enabled": True,
                    "schedule_windows": [{"start": "09:00", "end": "10:00"}],
                }
            )
            with patch("app.RunnerThread") as runner_type, patch.object(
                window, "_set_keep_awake", return_value=True
            ):
                window._launch_runner(window.project, "完整流程")

            self.assertTrue(window.scheduled_run)
            window.check_schedule(datetime(2026, 11, 8, 10, 0))
            runner_type.return_value.executor.request_pause.assert_called_once_with()
            self.assertEqual(window.pause_reason, "schedule")
        finally:
            window.runner = None
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_adjacent_schedule_windows_do_not_pause_and_legacy_time_does_not_launch(self) -> None:
        window = MainWindow()
        try:
            window.project_dir = Path("D:/测试项目")
            window.project["settings"].update(
                {
                    "schedule_enabled": True,
                    "schedule_windows": [
                        {"start": "09:00", "end": "10:00"},
                        {"start": "10:00", "end": "11:00"},
                    ],
                }
            )
            window.runner = MagicMock()
            window.scheduled_run = True

            window.check_schedule(datetime(2026, 11, 8, 10, 0))

            window.runner.executor.request_pause.assert_not_called()
            window.runner = None
            window.project["settings"]["schedule_windows"] = []
            window.project["settings"]["schedule_time"] = "09:00"
            with patch.object(window, "validate_flow", return_value=True), patch.object(
                window, "_launch_runner"
            ) as launch:
                window.check_schedule(datetime(2026, 11, 8, 9, 0))
                window.check_schedule(datetime(2026, 11, 8, 9, 0, 30))

            launch.assert_not_called()
        finally:
            window.runner = None
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_excel_write_can_only_be_added_inside_a_loop(self) -> None:
        window = MainWindow()
        try:
            with patch.object(QMessageBox, "information") as information:
                window.add_step("excel_write")
            self.assertEqual(window.project["steps"], [])
            information.assert_called_once()

            window.add_step("loop")
            loop_labels = [label.text() for label in window.inspector.findChildren(QLabel)]
            self.assertNotIn("成功后写入列", loop_labels)
            window.add_step("excel_write")
            write = window.project["steps"][0]["children"][0]
            self.assertEqual(write["type"], "excel_write")
            labels = [label.text() for label in window.inspector.findChildren(QLabel)]
            self.assertIn("写入列", labels)
            self.assertIn("写入内容", labels)
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_undo_redo_and_nested_loop(self) -> None:
        window = MainWindow()
        try:
            window.add_step("loop")
            outer_id = window.project["steps"][0]["id"]
            window.add_step("loop")
            self.assertEqual(len(window.project["steps"][0]["children"]), 1)
            window.undo()
            self.assertEqual(len(window.project["steps"][0]["children"]), 0)
            window.redo()
            self.assertEqual(len(window.project["steps"][0]["children"]), 1)
            window.rebuild_tree(outer_id)
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_multiple_selected_steps_are_deleted_once_and_can_be_undone(self) -> None:
        window = MainWindow()
        try:
            loop = default_step("loop")
            child = default_step("wait")
            keep = default_step("note")
            remove = default_step("text")
            loop["children"] = [child]
            window.project["steps"] = [loop, keep, remove]
            window._reset_history()
            window.rebuild_tree()

            window.item_by_id[loop["id"]].setSelected(True)
            window.item_by_id[child["id"]].setSelected(True)
            window.item_by_id[remove["id"]].setSelected(True)
            window.delete_step()

            self.assertEqual(window.project["steps"], [keep])
            self.assertIn("已删除 2 个步骤", window.status_label.text())
            window.undo()
            self.assertEqual([step["id"] for step in window.project["steps"]], [loop["id"], keep["id"], remove["id"]])
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_click_mode_uses_dynamic_single_choice(self) -> None:
        window = MainWindow()
        try:
            window.add_step("click")
            step = window.project["steps"][0]
            self.assertEqual(step["before_wait"], 0.5)
            window.inspector._change_click_mode("image")
            self.assertEqual(step["target_mode"], "image")
            labels = [label.text() for label in window.inspector.findChildren(QLabel)]
            buttons = [button.text() for button in window.inspector.findChildren(QPushButton)]
            self.assertNotIn("X 坐标", labels)
            self.assertIn("候选模板", labels)
            self.assertIn("预览模板", buttons)
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_collaboration_loop_uses_batch_selector_instead_of_excel_fields(self) -> None:
        window = MainWindow()
        try:
            window.add_step("loop")
            step = window.project["steps"][0]
            step["source_mode"] = "collaboration"
            step["batch_id"] = "batch-1"
            window.inspector._collaboration_batches = lambda: [{"id": "batch-1", "name": "八月任务"}]
            window.inspector.set_step(step)
            labels = [label.text() for label in window.inspector.findChildren(QLabel)]
            buttons = [button.text() for button in window.inspector.findChildren(QPushButton)]
            self.assertIn("任务批次", labels)
            self.assertIn("必填结果列", labels)
            self.assertNotIn("Excel 文件", labels)
            self.assertIn("打开协同管理与数据导入", buttons)
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_collaboration_dialog_roles_and_buttons_are_chinese(self) -> None:
        window = MainWindow()
        try:
            with tempfile.TemporaryDirectory() as temp:
                window.settings = QSettings(str(Path(temp) / "settings.ini"), QSettings.Format.IniFormat)
                window.settings.setValue("collaboration/role", "local")
                dialog = CollaborationDialog(window)
                try:
                    roles = [dialog.role.itemText(index) for index in range(dialog.role.count())]
                    buttons = [button.text() for button in dialog.findChildren(QPushButton)]
                    self.assertIn("主电脑（服务、管理并可执行）", roles)
                    self.assertIn("副电脑（领取并执行任务）", roles)
                    self.assertIn("导出数据库数据为 Excel", buttons)
                    self.assertIn("使用密钥连接主电脑", buttons)
                    self.assertTrue(dialog.dsn.isHidden())
                    self.assertTrue(dialog.service_port.isHidden())
                    self.assertEqual(dialog.max_secondaries.value(), 5)
                    self.assertEqual(dialog.max_secondaries.suffix(), " 台")
                    self.assertIn("安装配置未完成", dialog.database_status.text())
                finally:
                    dialog.close()
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_secondary_profile_keeps_installed_main_separate(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            def profile(org, name):
                if org.endswith("secondary.ini"):
                    return QSettings(org, QSettings.Format.IniFormat)
                return QSettings(str(Path(temp) / (name + ".ini")), QSettings.Format.IniFormat)

            with patch.dict(os.environ, LOCALAPPDATA=temp), patch("app.QSettings", side_effect=profile) as factory, \
                    patch.object(MainWindow, "_adopt_installed_main_config") as adopt:
                factory.Status = QSettings.Status
                main = app.workstation_settings()
                main.setValue("collaboration/role", "main")
                main.setValue("collaboration/token", "original")
                window = MainWindow(secondary_profile=True)
                self.addCleanup(window.close)
                adopt.assert_not_called()
                self.assertIn("副电脑", window.windowTitle())
                self.assertEqual(window.settings.value("collaboration/role"), "secondary")
                self.assertFalse(window.settings.contains("collaboration/token"))
                with patch("app.CollaborationDialog") as pairing:
                    window.show_startup_dialogs()
                    pairing.return_value.exec.assert_called_once()
                window.settings.setValue("collaboration/worker_id", "mock-worker")
                window.settings.setValue("collaboration/token", "paired")
                window.settings.sync()
                self.assertEqual(app.workstation_settings(True).value("collaboration/token"), "paired")
                self.assertTrue((Path(temp) / "DesktopFlowWorkshop/secondary.ini").is_file())
                with patch("app.CollaborationDialog") as pairing:
                    window.show_startup_dialogs()
                    pairing.assert_not_called()
                self.assertEqual(main.value("collaboration/token"), "original")
                self.assertEqual(main.value("collaboration/role"), "main")
                with patch("app.unprotect_secret", return_value="test"):
                    self.assertEqual(window.collaboration_client().outbox_path.name, "pending_results_secondary.outbox")
                with patch.object(window, "collaboration_client") as client:
                    client.return_value.stats.side_effect = RuntimeError("凭据失效")
                    dialog = CollaborationDialog(window)
                    self.addCleanup(dialog.close)
                    self.assertFalse(dialog.role.isEnabled())
                    self.assertIn("未连接", dialog.node_status.text())
                    self.assertIn("凭据失效", dialog.secondary_message.text())
                    client.return_value.stats.side_effect = None
                    client.return_value.host = "test-host"
                    dialog._check_secondary()
                    self.assertIn("已连接主电脑 test-host", dialog.node_status.text())

    def test_installed_main_role_and_database_connection_are_adopted(self) -> None:
        window = MainWindow()
        try:
            with tempfile.TemporaryDirectory() as temp:
                program_data = Path(temp) / "DesktopFlowWorkshop"
                program_data.mkdir()
                (program_data / "installation.json").write_text(
                    json.dumps({"role": "main"}), encoding="utf-8"
                )
                dsn = "postgresql://desktop_flow:generated@127.0.0.1:55432/desktop_flow"
                (program_data / "coordinator.json").write_text(
                    json.dumps({"dsn": dsn, "admin_token": "generated-admin", "port": 39842}),
                    encoding="utf-8",
                )
                window.settings = QSettings(str(Path(temp) / "settings.ini"), QSettings.Format.IniFormat)
                with patch.dict(os.environ, {"PROGRAMDATA": temp}):
                    window._adopt_installed_main_config()

                self.assertEqual(window.settings.value("collaboration/role"), "main")
                self.assertEqual(unprotect_secret(str(window.settings.value("collaboration/dsn"))), dsn)
        finally:
            window.hotkeys.close_listener()
            window.close()

    def test_installed_main_starts_without_manual_database_configuration(self) -> None:
        window = MainWindow()
        try:
            with tempfile.TemporaryDirectory() as temp:
                window.settings = QSettings(str(Path(temp) / "settings.ini"), QSettings.Format.IniFormat)
                dsn = "postgresql://desktop_flow:generated@127.0.0.1:55432/desktop_flow"
                window.settings.setValue("collaboration/role", "main")
                window.settings.setValue("collaboration/dsn", protect_secret(dsn))
                window.settings.setValue("collaboration/port", 39842)
                with patch.object(window, "configure_main_collaboration") as configure, patch.object(
                    window, "show_recent_projects"
                ):
                    window.show_startup_dialogs()
                configure.assert_called_once_with(dsn, 39842, True, 5)
        finally:
            window.hotkeys.close_listener()
            window.close()

    def test_main_can_apply_a_custom_secondary_limit(self) -> None:
        window = MainWindow()
        try:
            with tempfile.TemporaryDirectory() as temp:
                window.settings = QSettings(str(Path(temp) / "settings.ini"), QSettings.Format.IniFormat)
                dialog = CollaborationDialog(window)
                dialog.dsn.setText("postgresql://local/test")
                dialog.max_secondaries.setValue(8)
                dialog.main_participates.setChecked(False)
                with patch.object(window, "configure_main_collaboration") as configure, patch.object(
                    dialog, "_load_batches"
                ):
                    dialog._start_main()

                configure.assert_called_once_with("postgresql://local/test", 39842, False, 8)
                self.assertIn("允许 8 台副电脑", dialog.main_message.text())
                dialog.close()
        finally:
            window.hotkeys.close_listener()
            window.close()

    def test_template_preview_shows_image_name_and_dimensions(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "中文模板.png"
            Image.new("RGB", (320, 180), "white").save(path)
            dialog = TemplatePreviewDialog(path)
            try:
                self.assertEqual(dialog.original_pixmap.size().toTuple(), (320, 180))
                self.assertIn("中文模板.png", dialog.info_label.text())
                self.assertIn("320 × 180", dialog.info_label.text())
                self.assertFalse(dialog.image_label.pixmap().isNull())
            finally:
                dialog.close()

    def test_captured_template_is_saved_without_automatic_preview(self) -> None:
        window = MainWindow()
        try:
            with tempfile.TemporaryDirectory() as temp:
                window.project_dir = Path(temp)
                window.add_step("click")
                step = window.project["steps"][0]
                capture = MagicMock()
                capture.exec.return_value = QDialog.DialogCode.Accepted
                capture.selected_pixmap.return_value.save.side_effect = (
                    lambda path, _format: Image.new("RGB", (40, 20), "white").save(path) is None
                )
                with patch("app.ScreenCaptureDialog", return_value=capture), patch("app.TemplatePreviewDialog") as preview:
                    window._show_capture("template", step)

                saved = Path(temp) / step["image"]
                self.assertTrue(saved.exists())
                preview.assert_not_called()
                self.assertIn("模板已保存", window.status_label.text())
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_coordinate_picker_minimizes_and_restores_window(self) -> None:
        window = MainWindow()
        try:
            window.add_step("click")
            window.show()
            dialog = MagicMock()
            dialog.position = QPoint(123, 456)
            dialog.exec.side_effect = lambda: (
                self.assertTrue(window.isMinimized()) or QDialog.DialogCode.Accepted
            )
            with patch("app.CoordinatePickerDialog", return_value=dialog):
                window.pick_mouse_position()

            self.assertFalse(window.isMinimized())
            self.assertEqual((window.inspector.step["x"], window.inspector.step["y"]), (123, 456))
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_recent_projects_are_deduplicated_and_persisted(self) -> None:
        window = MainWindow()
        try:
            with tempfile.TemporaryDirectory() as temp:
                window.settings = QSettings(str(Path(temp) / "settings.ini"), QSettings.Format.IniFormat)
                window.recent_projects = []
                first = Path(temp) / "项目一"
                second = Path(temp) / "项目二"
                window.project["name"] = "项目一"
                window._remember_project(first)
                window.project["name"] = "项目二"
                window._remember_project(second)
                window._remember_project(first)

                self.assertEqual(len(window.recent_projects), 2)
                self.assertEqual(Path(window.recent_projects[0]["path"]), first.resolve())
                self.assertEqual(len(window._load_recent_projects()), 2)
                dialog = RecentProjectsDialog(window.recent_projects, window)
                try:
                    self.assertEqual(dialog.selected_path(), first.resolve())
                finally:
                    dialog.close()
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_project_changes_are_automatically_saved(self) -> None:
        window = MainWindow()
        try:
            with tempfile.TemporaryDirectory() as temp:
                window.project_dir = Path(temp)
                window.add_step("wait")
                self.assertTrue(window.dirty)
                QTest.qWait(650)
                self.app.processEvents()

                self.assertFalse(window.dirty)
                self.assertTrue((Path(temp) / "project.json").exists())
                self.assertIn("已自动保存", window.status_label.text())
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_file_menu_uses_history_instead_of_manual_save(self) -> None:
        window = MainWindow()
        try:
            file_action = window.menuBar().actions()[0]
            file_menu = file_action.menu()
            labels = [action.text() for action in file_menu.actions()]
            self.assertIn("历史项目", labels)
            self.assertNotIn("保存项目", labels)
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_template_capture_includes_all_screens_and_layered_windows(self) -> None:
        with patch("PIL.ImageGrab.grab", return_value=Image.new("RGB", (32, 32))) as grab:
            dialog = ScreenCaptureDialog()
        try:
            grab.assert_called_once_with(all_screens=True, include_layered_windows=True)
            self.assertFalse(dialog.capture.isNull())
            self.assertEqual(dialog.capture.size(), dialog.screen_geometry.size())
        finally:
            dialog.close()

    def test_escape_cancels_template_capture_even_when_focus_is_elsewhere(self) -> None:
        other = QComboBox()
        with patch("PIL.ImageGrab.grab", return_value=Image.new("RGB", (32, 32))):
            dialog = ScreenCaptureDialog()
        try:
            dialog.show()
            other.show()
            other.setFocus()
            self.app.processEvents()
            QTest.keyClick(other, Qt.Key.Key_Escape)
            self.app.processEvents()
            self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
            self.assertFalse(dialog.isVisible())
        finally:
            dialog.close()
            other.close()

    def test_project_settings_edits_multiple_schedule_windows_in_chinese(self) -> None:
        window = MainWindow()
        window.project["settings"]["schedule_windows"] = [
            {"start": "08:30", "end": "12:00"},
            {"start": "14:00", "end": "18:00"},
        ]
        dialog = ProjectSettingsDialog(window.project, window)
        try:
            self.assertEqual(dialog.schedule_table.rowCount(), 2)
            dialog.schedule_table.selectRow(0)
            dialog.remove_schedule_window_rows()
            dialog.add_schedule_window_row("18:30", "20:00")
            dialog.apply(window.project)

            self.assertEqual(
                window.project["settings"]["schedule_windows"],
                [
                    {"start": "14:00", "end": "18:00"},
                    {"start": "18:30", "end": "20:00"},
                ],
            )
            button_texts = [button.text() for button in dialog.findChildren(QPushButton)]
            self.assertIn("添加时段", button_texts)
            self.assertIn("删除所选时段", button_texts)
        finally:
            dialog.close()
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_global_screen_button_sets_clears_and_preserves_cancelled_selection(self) -> None:
        window = MainWindow()
        try:
            self.assertEqual(window.global_region_btn.text(), "全局范围：全屏")
            with patch("app.ScreenCaptureDialog") as dialog_type, patch.object(
                window, "mark_dirty"
            ) as mark_dirty:
                dialog_type.return_value.exec.return_value = QDialog.DialogCode.Accepted
                dialog_type.return_value.global_region.return_value = [-120, 40, 800, 600]
                window.set_global_screen_region()

            self.assertEqual(window.project["screen"]["region"], [-120, 40, 800, 600])
            self.assertEqual(window.global_region_btn.text(), "全局范围：已设置")
            self.assertIn("-120,40,800,600", window.global_region_btn.toolTip())
            mark_dirty.assert_called_once_with()

            with patch.object(
                QMessageBox,
                "question",
                return_value=QMessageBox.StandardButton.No,
            ), patch.object(window, "mark_dirty") as mark_dirty:
                window.set_global_screen_region()

            self.assertIsNone(window.project["screen"]["region"])
            self.assertEqual(window.global_region_btn.text(), "全局范围：全屏")
            mark_dirty.assert_called_once_with()

            with patch("app.ScreenCaptureDialog") as dialog_type, patch.object(
                window, "mark_dirty"
            ) as mark_dirty:
                dialog_type.return_value.exec.return_value = QDialog.DialogCode.Rejected
                window.set_global_screen_region()

            self.assertIsNone(window.project["screen"]["region"])
            mark_dirty.assert_not_called()
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_spinbox_up_and_down_buttons_are_large_and_clickable(self) -> None:
        window = MainWindow()
        dialog = ProjectSettingsDialog(window.project, window)
        try:
            dialog.show()
            self.app.processEvents()
            spin = dialog.mask_keep_last
            option = QStyleOptionSpinBox()
            spin.initStyleOption(option)
            up = spin.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, option, QStyle.SubControl.SC_SpinBoxUp, spin)
            down = spin.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, option, QStyle.SubControl.SC_SpinBoxDown, spin)
            self.assertGreaterEqual(up.width(), 27)
            self.assertGreaterEqual(down.width(), 27)
            value = spin.value()
            QTest.mouseClick(spin, Qt.MouseButton.LeftButton, pos=up.center())
            self.assertEqual(spin.value(), value + 1)
            QTest.mouseClick(spin, Qt.MouseButton.LeftButton, pos=down.center())
            self.assertEqual(spin.value(), value)
        finally:
            dialog.close()
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_combobox_dropdown_button_matches_spinbox_size_and_opens(self) -> None:
        window = MainWindow()
        combo = QComboBox(window)
        try:
            combo.addItems(["选项一", "选项二"])
            combo.resize(260, 34)
            combo.show()
            self.app.processEvents()
            option = QStyleOptionComboBox()
            combo.initStyleOption(option)
            arrow = combo.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option, QStyle.SubControl.SC_ComboBoxArrow, combo)
            self.assertGreaterEqual(arrow.width(), 27)
            QTest.mouseClick(combo, Qt.MouseButton.LeftButton, pos=arrow.center())
            self.app.processEvents()
            self.assertTrue(combo.view().isVisible())
        finally:
            combo.hidePopup()
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_drag_reorders_and_changes_hierarchy(self) -> None:
        window = MainWindow()
        try:
            loop = default_step("loop")
            child = default_step("wait")
            note = default_step("note")
            loop["children"] = [child]
            window.project["steps"] = [loop, note]
            window._reset_history()
            window.rebuild_tree()

            window.move_step_by_drag(child["id"], {"kind": "outdent"})
            self.assertEqual([step["id"] for step in window.project["steps"]], [loop["id"], child["id"], note["id"]])

            window.move_step_by_drag(note["id"], {"kind": "into_loop", "target_id": loop["id"], "label": "Excel 循环"})
            self.assertEqual([step["id"] for step in loop["children"]], [note["id"]])

            window.move_step_by_drag(child["id"], {"kind": "before", "target_id": loop["id"]})
            self.assertEqual([step["id"] for step in window.project["steps"]], [child["id"], loop["id"]])

            before = window._snapshot_project()
            window.move_step_by_drag(loop["id"], {"kind": "before", "target_id": note["id"]})
            self.assertEqual(window._snapshot_project(), before)
            self.assertIn("不能把步骤拖入自身", window.status_label.text())
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_drag_hints_explain_level_changes(self) -> None:
        self.assertEqual(
            WorkflowTree._hint_for_spec({"kind": "outdent"})[0],
            "← 移到上一层级",
        )
        self.assertIn(
            "进入下一层级",
            WorkflowTree._hint_for_spec({"kind": "into_loop", "label": "循环"})[0],
        )

    def test_drag_move_is_dispatched_only_after_native_drag_returns(self) -> None:
        window = MainWindow()
        try:
            loop = default_step("loop")
            step = default_step("wait")
            window.project["steps"] = [step, loop]
            window.rebuild_tree(step["id"])
            emitted: list[str] = []
            emitted_during_native_drag: list[int] = []
            window.tree.move_requested.connect(lambda source_id, _spec: emitted.append(source_id))
            event = MagicMock()

            def native_drag(_actions: Qt.DropAction) -> None:
                with patch.object(
                    window.tree,
                    "_calculate_drop",
                    return_value={"kind": "into_loop", "target_id": loop["id"], "label": "Excel 循环"},
                ):
                    window.tree.dropEvent(event)
                self.app.processEvents()
                emitted_during_native_drag.append(len(emitted))

            with patch.object(QTreeWidget, "startDrag", side_effect=native_drag):
                window.tree.startDrag(Qt.DropAction.MoveAction)

            self.assertEqual(emitted_during_native_drag, [0])
            self.assertEqual(emitted, [step["id"]])
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_estimate_updates_across_midnight_pause_finish_and_reset(self) -> None:
        window = MainWindow()
        try:
            with patch("app.time.monotonic") as clock, patch("app.datetime") as date, \
                 patch.object(window, "_restore_main_window"), patch.object(window, "_set_keep_awake"):
                clock.return_value = 0
                window.on_run_event("progress", {"unit": "行", "processed": 0, "total": 10})
                self.assertIn("估算中", window.estimate_label.text())
                clock.return_value = 20
                date.now.return_value = datetime(2026, 12, 31, 23, 59, 0)
                window.on_run_event("progress", {"unit": "行", "processed": 2, "total": 10})
                self.assertEqual(window.estimate_label.text(), "预计完成 明天 00:00:20")
                self.assertEqual(window.elapsed_label.text(), "已运行 00:00:20")
                self.assertEqual(window.remaining_label.text(), "预计剩余 00:01:20")
                window.on_run_event("status", {"status": "paused"})
                self.assertIn("已暂停", window.estimate_label.text())
                clock.return_value = 140
                window._refresh_estimate()
                self.assertEqual(window.elapsed_label.text(), "已运行 00:00:20")
                self.assertEqual(window.remaining_label.text(), "预计剩余 00:01:20")
                date.now.return_value = datetime(2027, 1, 1, 0, 1, 0)
                window.on_run_event("status", {"status": "running"})
                self.assertEqual(window.estimate_label.text(), "预计完成 00:02:20")
                window.on_run_event("schedule_pause", {})
                clock.return_value = 200
                date.now.return_value = datetime(2027, 1, 1, 0, 2, 0)
                window.on_run_event("schedule_resume", {})
                self.assertEqual(window.estimate_label.text(), "预计完成 00:03:20")
                clock.return_value = 203
                window._refresh_estimate()
                self.assertEqual(window.elapsed_label.text(), "已运行 00:00:23")
                self.assertEqual(window.remaining_label.text(), "预计剩余 00:01:17")
                window.finish_run_ui({"status": "completed"})
                clock.return_value = 500
                window._refresh_estimate()
                self.assertEqual(window.elapsed_label.text(), "已运行 00:00:23")
                self.assertTrue(window.remaining_label.isHidden())
                self.assertEqual(window.estimate_label.text(), "本机结束 00:02:00")
                window._set_task_progress()
                self.assertEqual(window.elapsed_label.text(), "已运行 00:00:00")
                self.assertEqual(window.remaining_label.text(), "预计剩余 --:--:--")
                self.assertEqual(window.estimate_label.text(), "预计完成 --:--:--")
                window.finish_run_ui({"status": "stopped"})
                self.assertTrue(window.estimate_label.isHidden())
        finally:
            window.close()

    def test_task_progress_survives_pause_and_resets_on_project_open(self) -> None:
        window = MainWindow()
        try:
            window.resize(740, 500)
            window.show()
            window.on_run_event("progress", {"unit": "行", "processed": 2, "total": 3})
            window.on_run_event("status", {"status": "paused", "message": "已暂停"})
            self.app.processEvents()
            self.assertTrue(window.task_progress.isVisible())
            self.assertEqual(window.progress_count.text(), "行 2/3")
            self.assertEqual(window.task_progress.value(), 66)
            self.assertEqual(window.progress_percent.text(), "66%")
            self.assertGreater(window.task_progress.x(), window.metrics_label.x())
            with tempfile.TemporaryDirectory() as temp:
                save_project(Path(temp), new_project())
                self.assertTrue(window._open_project_directory(Path(temp)))
                self.assertEqual(window.task_progress.value(), 0)
                self.assertEqual(window.progress_percent.text(), "0%")
        finally:
            window.close()

    def test_run_minimizes_window_and_completion_restores_it(self) -> None:
        window = MainWindow()
        try:
            window.show()
            with patch("app.RunnerThread") as runner_type, patch.object(
                window, "_set_keep_awake", return_value=True
            ) as keep_awake:
                runner = runner_type.return_value
                runner.start.side_effect = lambda: self.assertTrue(window.isMinimized())
                window._launch_runner({}, "测试流程")
                runner.start.assert_called_once_with()
                with patch("app.ctypes.windll.user32.ShowWindow") as restore, patch(
                    "app.ctypes.windll.user32.SetForegroundWindow"
                ):
                    window.finish_run_ui({"status": "completed", "message": "全部步骤执行完成"})
                keep_awake.assert_any_call(True)
                keep_awake.assert_any_call(False)
            self.app.processEvents()
            self.assertFalse(window.isMinimized())
            self.assertEqual(restore.call_args.args[1], 9)
            self.assertIn("执行完成", window.status_label.text())
            window.runner = None
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_failed_run_shows_time_and_locates_exact_screenshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            screenshot = Path(temp) / "错误截图" / "报错_20261110_192216_123_鼠标点击.png"
            screenshot.parent.mkdir()
            screenshot.write_bytes(b"png")
            window = MainWindow()
            try:
                data = {
                    "status": "failed",
                    "message": "指定图片未出现在屏幕范围内",
                    "run_dir": str(Path(temp) / "runs" / "current"),
                    "errors": 1,
                    "skipped": 0,
                    "error_time": "2026-11-10T19:22:16.123",
                    "error_screenshot_path": str(screenshot),
                    "failure_loop_context": [
                        {"name": "外层循环", "mode": "excel", "sequence": 12, "row": 13},
                        {"name": "内层循环", "mode": "excel", "sequence": 3, "row": 4},
                    ],
                }
                with patch.object(window, "_restore_main_window"), patch.object(QMessageBox, "critical"):
                    window.finish_run_ui(data)

                self.assertIn("执行失败时间：2026-11-10 19:22:16", window.status_label.text())
                self.assertIn(
                    "失败循环：“外层循环”第12次（Excel第13行） → “内层循环”第3次（Excel第4行）",
                    window.status_label.text(),
                )
                self.assertEqual(window.error_screenshot_btn.text(), "定位报错截图")
                self.assertFalse(window.error_screenshot_btn.isHidden())
                self.assertTrue(window.error_screenshot_btn.isEnabled())
                with patch("app.QProcess.startDetached", return_value=True) as start_detached:
                    window.open_error_screenshot()
                start_detached.assert_called_once_with(
                    "explorer.exe", [f"/select,{screenshot}"]
                )
            finally:
                window.runner = None
                window.dirty = False
                window.hotkeys.close_listener()
                window.close()

    def test_failure_loop_context_formats_local_nested_collaboration_and_empty(self) -> None:
        self.assertEqual(app.format_failure_loop_context([]), "")
        self.assertEqual(
            app.format_failure_loop_context(
                [{"name": "Excel 循环", "mode": "excel", "sequence": 2, "row": 3}]
            ),
            "“Excel 循环”第2次（Excel第3行）",
        )
        self.assertEqual(
            app.format_failure_loop_context(
                [
                    {"name": "外层", "mode": "excel", "sequence": 2, "row": 3},
                    {"name": "协同循环", "mode": "collaboration", "sequence": 8, "row": 26},
                ]
            ),
            "“外层”第2次（Excel第3行） → “协同循环”第8次（源数据第26行）",
        )

    def test_error_screenshot_button_clears_stale_or_missing_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            screenshot = Path(temp) / "错误截图" / "本次错误.png"
            screenshot.parent.mkdir()
            screenshot.write_bytes(b"png")
            window = MainWindow()
            try:
                failed = {
                    "status": "failed",
                    "message": "运行失败",
                    "run_dir": "",
                    "errors": 1,
                    "skipped": 0,
                    "error_time": "时间格式异常",
                    "error_screenshot_path": str(screenshot),
                }
                with patch.object(window, "_restore_main_window"), patch.object(QMessageBox, "critical"):
                    window.finish_run_ui(failed)
                self.assertIn("执行失败时间：时间格式异常", window.status_label.text())

                screenshot.unlink()
                with patch.object(QMessageBox, "warning") as warning, patch(
                    "app.QProcess.startDetached"
                ) as start_detached:
                    window.open_error_screenshot()
                warning.assert_called_once()
                start_detached.assert_not_called()
                self.assertTrue(window.error_screenshot_btn.isHidden())
                self.assertIsNone(window._last_error_screenshot)

                with patch.object(window, "_restore_main_window"), patch.object(QMessageBox, "critical"):
                    window.finish_run_ui(
                        {"status": "failed", "message": "线程异常", "errors": 1, "skipped": 0}
                    )
                self.assertEqual(window.status_label.text(), "执行失败｜线程异常")
                self.assertTrue(window.error_screenshot_btn.isHidden())

                screenshot.write_bytes(b"png")
                failed["error_screenshot_path"] = str(screenshot)
                with patch.object(window, "_restore_main_window"), patch.object(QMessageBox, "critical"):
                    window.finish_run_ui(failed)
                window.runner = None
                with patch("app.RunnerThread") as runner_type, patch.object(
                    window, "_set_keep_awake", return_value=True
                ):
                    window._launch_runner({}, "下一次流程")
                    runner_type.return_value.start.assert_called_once_with()
                self.assertTrue(window.error_screenshot_btn.isHidden())
                self.assertIsNone(window._last_error_screenshot)
            finally:
                window.runner = None
                window.dirty = False
                window.hotkeys.close_listener()
                window.close()

    def test_run_is_blocked_when_windows_rejects_keep_awake_request(self) -> None:
        window = MainWindow()
        try:
            with patch.object(window, "_set_keep_awake", return_value=False), patch.object(
                QMessageBox, "critical"
            ) as critical, patch("app.RunnerThread") as runner_type:
                window._launch_runner({}, "测试流程")

            critical.assert_called_once()
            runner_type.assert_not_called()
            self.assertIsNone(window.runner)
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()

    def test_keep_awake_uses_windows_execution_state_flags(self) -> None:
        window = MainWindow()
        try:
            with patch("app.ctypes.windll.kernel32.SetThreadExecutionState", return_value=1) as set_state:
                self.assertTrue(window._set_keep_awake(True))
                self.assertTrue(window._set_keep_awake(False))

            self.assertEqual(set_state.call_args_list[0].args[0], 0x80000003)
            self.assertEqual(set_state.call_args_list[1].args[0], 0x80000000)
        finally:
            window.dirty = False
            window.hotkeys.close_listener()
            window.close()


if __name__ == "__main__":
    unittest.main()
