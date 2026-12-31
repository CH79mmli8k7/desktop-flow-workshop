from __future__ import annotations

import copy
import ctypes
import json
import math
import os
import secrets
import socket
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QByteArray, QEasingCurve, QLibraryInfo, QLocale, QObject, QPoint, QProcess, QRect, QSettings, QThread, QTime, QTimer, QTranslator, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QAction, QColor, QCloseEvent, QCursor, QFont, QFontDatabase, QIcon, QKeySequence, QPainter, QPalette, QPen, QPixmap, QShortcut, QTransform
from PySide6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QBoxLayout,
    QCheckBox,
    QButtonGroup,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRubberBand,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QStyle,
    QTabWidget,
    QDoubleSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QTreeWidgetItemIterator,
    QVBoxLayout,
    QWidget,
    QInputDialog,
    QListWidget,
    QListWidgetItem,
    QRadioButton,
    QTimeEdit,
)

from collaboration import (
    Coordinator,
    CoordinatorClient,
    DEFAULT_MAX_SECONDARIES,
    MAX_SECONDARIES,
    PostgresTaskStore,
    SERVICE_PORT,
    certificate_fingerprint,
    check_credential_store,
    create_project_package,
    discover_coordinators,
    export_tasks_to_excel,
    extract_project_package,
    protect_secret,
    read_excel_rows,
    unprotect_secret,
    workflow_fingerprint,
)

from core import (
    APP_NAME,
    APP_VERSION,
    ERROR_POLICIES,
    PROJECT_FILE,
    STEP_TYPES,
    TaskEstimate,
    active_schedule_window,
    default_step,
    estimated_finish,
    format_duration,
    excel_headers,
    iter_steps,
    load_project,
    new_id,
    new_project,
    parse_region,
    project_relative_path,
    resolve_project_path,
    safe_filename,
    save_project,
    template_paths,
    validate_project,
)
from executor import WorkflowExecutor


STEP_ROLE = Qt.ItemDataRole.UserRole
BRANCH_ROLE = Qt.ItemDataRole.UserRole + 1
TYPE_ROLE = Qt.ItemDataRole.UserRole + 2
APP_ICON_PATH = Path(__file__).resolve().parent / "assets" / "app_icon.ico"

STEP_ICONS = {
    "launch_app": 0xE78B, "click": 0xE7C9, "text": 0xE70F, "hotkey": 0xE765,
    "wait": 0xE823, "screenshot": 0xE722, "image_check": 0xE721, "image_wait": 0xE916,
    "loop": 0xE8EE, "excel_write": 0xE8A5, "ocr": 0xE8A7, "breakpoint": 0xE7C1,
}


@lru_cache(maxsize=64)
def command_icon(glyph: int, light: bool = False, fallback: str = "+") -> QIcon:
    families = QFontDatabase.families()
    family = next((name for name in ("Segoe Fluent Icons", "Segoe MDL2 Assets") if name in families), "")
    pixmap = QPixmap(32, 32)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    font = QFont(family) if family else QApplication.font()
    font.setPixelSize(14)
    painter.setFont(font)
    painter.setPen(QColor("#FFFFFF" if light else "#252525"))
    painter.drawText(QRect(0, 0, 16, 16), Qt.AlignmentFlag.AlignCenter, chr(glyph) if family else fallback)
    painter.end()
    return QIcon(pixmap)


def icon_button(text: str, glyph: int, fallback: str, slot: Callable) -> QPushButton:
    button = QPushButton(command_icon(glyph, fallback=fallback), "")
    button.setObjectName("CommandIcon")
    button.setAccessibleName(text)
    button.setToolTip(text)
    button.setFixedWidth(26)
    button.clicked.connect(slot)
    return button


class ElidingLabel(QLabel):
    def __init__(self) -> None:
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def paintEvent(self, _event: Any) -> None:
        area = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, area.width())
        painter = QPainter(self)
        self.style().drawItemText(
            painter, area, self.alignment(), self.palette(), self.isEnabled(), text, QPalette.ColorRole.WindowText
        )
        painter.end()


def format_failure_loop_context(context: Any) -> str:
    parts: list[str] = []
    for item in context if isinstance(context, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "Excel 循环"))
        sequence = item.get("sequence", "")
        row = item.get("row", "")
        source = "源数据" if item.get("mode") == "collaboration" else "Excel"
        parts.append(f"“{name}”第{sequence}次（{source}第{row}行）")
    return " → ".join(parts)


class WorkflowTree(QTreeWidget):
    move_requested = Signal(str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.drag_source_id = ""
        self.drop_spec: dict[str, Any] | None = None
        self.pending_move: tuple[str, dict[str, Any]] | None = None
        self.hint = QLabel(self.viewport())
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.hint.hide()
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)

    def startDrag(self, supported_actions: Qt.DropAction) -> None:
        item = self.currentItem()
        step_id = item.data(0, STEP_ROLE) if item else None
        if not step_id:
            return
        self.pending_move = None
        self.drag_source_id = str(step_id)
        super().startDrag(supported_actions)
        self._hide_hint()
        self.drag_source_id = ""
        pending_move = self.pending_move
        self.pending_move = None
        if pending_move:
            self.move_requested.emit(*pending_move)

    def dragEnterEvent(self, event: Any) -> None:
        if self.drag_source_id:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: Any) -> None:
        super().dragMoveEvent(event)
        self.drop_spec = self._calculate_drop(event.position().toPoint())
        if self.drop_spec:
            self._show_hint(*self._hint_for_spec(self.drop_spec))
            event.acceptProposedAction()
        else:
            self._show_hint("此处不能放置步骤", "error")
            event.ignore()

    def dragLeaveEvent(self, event: Any) -> None:
        self._hide_hint()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: Any) -> None:
        spec = self._calculate_drop(event.position().toPoint())
        self._hide_hint()
        if not self.drag_source_id or not spec:
            event.ignore()
            return
        source_id = self.drag_source_id
        self.drag_source_id = ""
        self.drop_spec = None
        self.pending_move = (source_id, spec)
        event.acceptProposedAction()

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        self.hint.setGeometry(10, max(8, self.viewport().height() - 46), max(100, self.viewport().width() - 20), 36)

    def _calculate_drop(self, position: QPoint) -> dict[str, Any] | None:
        source = self.item_by_step_id(self.drag_source_id)
        if not source:
            return None
        target = self.itemAt(position)
        source_rect = self.visualItemRect(source)
        if source.parent() and position.x() < source_rect.x() - max(6, self.indentation() // 3):
            return {"kind": "outdent"}
        if target is None:
            return {"kind": "root_end"}
        branch = target.data(0, BRANCH_ROLE)
        if branch:
            return {"kind": "into_branch", "parent_id": branch[0], "branch_key": branch[1], "label": target.text(0)}
        target_id = target.data(0, STEP_ROLE)
        if not target_id or str(target_id) == self.drag_source_id:
            return None
        target_step = target.data(0, TYPE_ROLE)
        target_rect = self.visualItemRect(target)
        enter_requested = position.x() >= target_rect.x() + self.indentation() // 2
        if target_step == "loop" and enter_requested:
            return {"kind": "into_loop", "target_id": str(target_id), "label": target.text(0)}
        midpoint = target_rect.center().y()
        return {
            "kind": "before" if position.y() < midpoint else "after",
            "target_id": str(target_id),
        }

    def item_by_step_id(self, step_id: str) -> QTreeWidgetItem | None:
        iterator = QTreeWidgetItemIterator(self)
        while iterator.value():
            item = iterator.value()
            if str(item.data(0, STEP_ROLE) or "") == step_id:
                return item
            iterator += 1
        return None

    @staticmethod
    def _hint_for_spec(spec: dict[str, Any]) -> tuple[str, str]:
        kind = spec["kind"]
        if kind in {"into_loop", "into_branch"}:
            return f"→ 进入下一层级：{spec.get('label', '')}", "deeper"
        if kind == "outdent":
            return "← 移到上一层级", "shallower"
        if kind == "root_end":
            return "↕ 移到顶层末尾", "order"
        return "↕ 调整同层执行顺序", "order"

    def _show_hint(self, text: str, style: str) -> None:
        colors = {
            "deeper": ("rgba(47, 47, 47, 235)", "#FFFFFF"),
            "shallower": ("rgba(74, 74, 74, 235)", "#FFFFFF"),
            "order": ("rgba(59, 59, 59, 225)", "#FFFFFF"),
            "error": ("rgba(20, 20, 20, 235)", "#FFFFFF"),
        }
        background, foreground = colors[style]
        self.hint.setText(text)
        self.hint.setStyleSheet(
            f"background: {background}; color: {foreground}; border-radius: 7px; padding: 7px; font-weight: 700;"
        )
        self.hint.raise_()
        self.hint.show()

    def _hide_hint(self) -> None:
        self.hint.hide()


class RunnerThread(QThread):
    event = Signal(str, object)

    def __init__(self, project_dir: Path, project: dict[str, Any], collaboration: Any | None = None) -> None:
        super().__init__()
        self.executor = WorkflowExecutor(project_dir, project, self._forward, collaboration=collaboration)

    def _forward(self, event: str, data: dict[str, Any]) -> None:
        if event in {"progress", "status", "schedule_pause", "schedule_resume", "breakpoint", "finished"}:
            data["tick"] = time.monotonic()
        self.event.emit(event, data)

    def run(self) -> None:
        try:
            self.executor.run()
        except Exception as exc:
            self.event.emit(
                "finished",
                {"status": "failed", "message": str(exc), "run_dir": "", "errors": 1, "skipped": 0},
            )


class HotkeyBridge(QWidget):
    toggle_pause = Signal()
    toggle_run = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.listener: Any | None = None
        try:
            from pynput import keyboard
            held = set()
            shortcuts = {keyboard.Key.f8: self.toggle_pause, keyboard.Key.f9: self.toggle_run}

            def on_press(key: Any) -> None:
                if key in shortcuts and key not in held:
                    held.add(key)
                    shortcuts[key].emit()

            def on_release(key: Any) -> None:
                held.discard(key)

            self.listener = keyboard.Listener(on_press=on_press, on_release=on_release)
            self.listener.daemon = True
            self.listener.start()
        except Exception:
            self.listener = None

    def close_listener(self) -> None:
        if self.listener:
            self.listener.stop()


class ScreenCaptureDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setCursor(Qt.CursorShape.CrossCursor)
        screens = QApplication.screens()
        self.screen_geometry = QRect()
        for screen in screens:
            self.screen_geometry = self.screen_geometry.united(screen.geometry())
        self.capture = self._grab_desktop(screens)
        self.setGeometry(self.screen_geometry)
        self.origin = QPoint()
        self.selection = QRect()
        self.dragging = False
        self.rubber_band = QRubberBand(QRubberBand.Shape.Rectangle, self)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.cancel_shortcut = QShortcut(QKeySequence("Esc"), self)
        self.cancel_shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self.cancel_shortcut.activated.connect(self.reject)

    def _grab_desktop(self, screens: list[Any]) -> QPixmap:
        if sys.platform == "win32":
            try:
                from PIL import ImageGrab
                from PIL.ImageQt import ImageQt

                image = ImageGrab.grab(all_screens=True, include_layered_windows=True)
                return QPixmap.fromImage(ImageQt(image)).scaled(
                    self.screen_geometry.size(),
                    Qt.AspectRatioMode.IgnoreAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            except Exception:
                pass
        capture = QPixmap(self.screen_geometry.size())
        capture.fill(QColor("#181818"))
        painter = QPainter(capture)
        for screen in screens:
            offset = screen.geometry().topLeft() - self.screen_geometry.topLeft()
            painter.drawPixmap(offset, screen.grabWindow(0))
        painter.end()
        return capture

    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.origin = event.position().toPoint()
            self.dragging = True
            self.selection = QRect(self.origin, self.origin)
            self.rubber_band.setGeometry(self.selection)
            self.rubber_band.show()

    def mouseMoveEvent(self, event: Any) -> None:
        if self.dragging and event.buttons() & Qt.MouseButton.LeftButton:
            self.selection = QRect(self.origin, event.position().toPoint()).normalized()
            self.rubber_band.setGeometry(self.selection)

    def mouseReleaseEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.dragging = False
            self.selection = QRect(self.origin, event.position().toPoint()).normalized()
            if self.selection.width() >= 3 and self.selection.height() >= 3:
                self.accept()

    def keyPressEvent(self, event: Any) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
        else:
            super().keyPressEvent(event)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._activate_capture)

    def _activate_capture(self) -> None:
        if self.isVisible():
            self.raise_()
            self.activateWindow()
            self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
            self.grabKeyboard()

    def done(self, result: int) -> None:
        self.releaseKeyboard()
        super().done(result)

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.drawPixmap(self.rect(), self.capture)
        painter.fillRect(self.rect(), QColor(20, 20, 20, 115))
        painter.setPen(QColor("white"))
        painter.drawText(24, 36, "拖动选择区域（支持窗口标题栏和任务栏），Esc 取消")
        if not self.selection.isEmpty():
            source = self.selection
            painter.drawPixmap(source, self.capture, source)

    def global_region(self) -> list[int]:
        return [
            self.selection.x() + self.screen_geometry.x(),
            self.selection.y() + self.screen_geometry.y(),
            self.selection.width(),
            self.selection.height(),
        ]

    def selected_pixmap(self) -> QPixmap:
        return self.capture.copy(self.selection)


class CoordinatePickerDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("坐标拾取")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedSize(460, 190)
        self.remaining = 3
        self.position = QPoint()
        layout = QVBoxLayout(self)
        frame = QFrame()
        frame.setObjectName("PickerCard")
        inner = QVBoxLayout(frame)
        title = QLabel("请把鼠标移动到目标位置")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setObjectName("PickerTitle")
        self.countdown = QLabel("3")
        self.countdown.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.countdown.setObjectName("PickerCountdown")
        hint = QLabel("倒计时结束时自动记录坐标｜按 Esc 取消")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hint.setObjectName("PickerHint")
        inner.addWidget(title)
        inner.addWidget(self.countdown)
        inner.addWidget(hint)
        layout.addWidget(frame)
        self.setStyleSheet(
            "#PickerCard { background: rgba(28, 28, 28, 235); border: 2px solid #D5D5D5; border-radius: 8px; }"
            "#PickerTitle { color: white; font-size: 20px; font-weight: 700; }"
            "#PickerCountdown { color: white; font-size: 56px; font-weight: 800; }"
            "#PickerHint { color: #DDDDDD; font-size: 13px; }"
        )
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        self.move(screen.geometry().center() - self.rect().center())
        self.timer.start(1000)

    def _tick(self) -> None:
        self.remaining -= 1
        if self.remaining <= 0:
            self.timer.stop()
            self.position = QCursor.pos()
            self.accept()
        else:
            self.countdown.setText(str(self.remaining))

    def keyPressEvent(self, event: Any) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
        else:
            super().keyPressEvent(event)


class MatchPreviewOverlay(QDialog):
    def __init__(self, box: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        virtual = QRect()
        for screen in QApplication.screens():
            virtual = virtual.united(screen.geometry())
        self.setGeometry(virtual)
        self.match_rect = QRect(
            int(box.left) - virtual.x(), int(box.top) - virtual.y(), int(box.width), int(box.height)
        )
        QTimer.singleShot(1800, self.accept)

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.setPen(QPen(QColor("#222222"), 5))
        painter.fillRect(self.match_rect, QColor(255, 255, 255, 35))
        painter.drawRect(self.match_rect)
        painter.setPen(QPen(QColor("#FFFFFF"), 2))
        painter.drawRect(self.match_rect)
        label = QRect(self.match_rect.x(), max(0, self.match_rect.y() - 30), 160, 26)
        painter.fillRect(label, QColor("#222222"))
        painter.setPen(QColor("white"))
        painter.drawText(label, Qt.AlignmentFlag.AlignCenter, "已找到匹配位置")


class TemplatePreviewDialog(QDialog):
    def __init__(self, path: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("模板截图预览")
        self.original_pixmap = QPixmap(str(path))
        if self.original_pixmap.isNull():
            raise ValueError(f"无法读取模板图片：{path}")
        preview = self.original_pixmap
        if preview.width() > 900 or preview.height() > 620:
            preview = preview.scaled(
                900,
                620,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        layout = QVBoxLayout(self)
        self.image_label = QLabel()
        self.image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_label.setPixmap(preview)
        self.image_label.setStyleSheet("background: #202020; border: 1px solid #444444; padding: 9px;")
        self.info_label = QLabel(
            f"{path.name}  ｜  {self.original_pixmap.width()} × {self.original_pixmap.height()} 像素"
        )
        self.info_label.setStyleSheet("color: #505050; padding: 2px 4px;")
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        buttons.rejected.connect(self.reject)
        layout.addWidget(self.image_label, 1)
        layout.addWidget(self.info_label)
        layout.addWidget(buttons)
        self.resize(
            min(960, max(440, preview.width() + 48)),
            min(760, max(260, preview.height() + 110)),
        )


class ActionRecorder(QObject):
    finished = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict[str, Any]] = []
        self.started = 0.0
        self.last_time = 0.0
        self.mouse_listener: Any | None = None
        self.keyboard_listener: Any | None = None
        self.modifiers: set[str] = set()

    def start(self) -> None:
        from pynput import keyboard, mouse

        self.events = []
        self.started = self.last_time = time.monotonic()
        modifier_names = {
            keyboard.Key.ctrl: "ctrl", keyboard.Key.ctrl_l: "ctrl", keyboard.Key.ctrl_r: "ctrl",
            keyboard.Key.shift: "shift", keyboard.Key.shift_l: "shift", keyboard.Key.shift_r: "shift",
            keyboard.Key.alt: "alt", keyboard.Key.alt_l: "alt", keyboard.Key.alt_r: "alt",
            keyboard.Key.cmd: "win", keyboard.Key.cmd_l: "win", keyboard.Key.cmd_r: "win",
        }

        def append(event_type: str, **data: Any) -> None:
            now = time.monotonic()
            self.events.append({"type": event_type, "delay": max(0.0, now - self.last_time), **data})
            self.last_time = now

        def on_click(x: int, y: int, button: Any, pressed: bool) -> None:
            if pressed:
                append("click", x=x, y=y, button=str(button).split(".")[-1])

        def on_press(key: Any) -> bool | None:
            if key == keyboard.Key.f10:
                self.finished.emit()
                return False
            if key in modifier_names:
                self.modifiers.add(modifier_names[key])
                return None
            char = getattr(key, "char", None)
            name = char if char else str(key).split(".")[-1]
            if self.modifiers:
                append("hotkey", keys="+".join(sorted(self.modifiers) + [name]))
            elif char and char.isprintable():
                append("text", text=char)
            else:
                append("hotkey", keys=name)
            return None

        def on_release(key: Any) -> None:
            if key in modifier_names:
                self.modifiers.discard(modifier_names[key])

        self.mouse_listener = mouse.Listener(on_click=on_click)
        self.keyboard_listener = keyboard.Listener(on_press=on_press, on_release=on_release)
        self.mouse_listener.start()
        self.keyboard_listener.start()

    def stop(self) -> list[dict[str, Any]]:
        for listener in (self.mouse_listener, self.keyboard_listener):
            if listener:
                listener.stop()
        return list(self.events)


class Inspector(QWidget):
    changed = Signal()
    capture_requested = Signal(str)
    position_requested = Signal()
    preview_excel_requested = Signal()
    preview_template_requested = Signal()
    test_image_requested = Signal()
    collaboration_requested = Signal()

    def __init__(
        self,
        project_dir: Callable[[], Path | None],
        collaboration_batches: Callable[[], list[dict[str, Any]]] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._project_dir = project_dir
        self._collaboration_batches = collaboration_batches or (lambda: [])
        self.step: dict[str, Any] | None = None
        self._building = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        context = QFrame()
        context.setObjectName("InspectorContext")
        context_layout = QVBoxLayout(context)
        context_layout.setContentsMargins(12, 10, 12, 9)
        context_layout.setSpacing(2)
        self.context_title = ElidingLabel()
        self.context_title.setObjectName("InspectorHeading")
        self.context_kind = QLabel()
        self.context_kind.setObjectName("WorkspaceDetails")
        context_layout.addWidget(self.context_title)
        context_layout.addWidget(self.context_kind)
        outer.addWidget(context)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.container = QWidget()
        self.container.setObjectName("InspectorForm")
        self.form = QFormLayout(self.container)
        self.form.setContentsMargins(12, 9, 12, 12)
        self.form.setHorizontalSpacing(9)
        self.form.setVerticalSpacing(5)
        self.form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.form.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.scroll.setWidget(self.container)
        outer.addWidget(self.scroll)
        self.show_empty()

    def show_empty(self) -> None:
        self._clear()
        self.refresh_context()
        hint = QLabel("从中央流程列表选择一个步骤，查看和编辑参数。")
        hint.setWordWrap(True)
        hint.setObjectName("EmptyHint")
        self.form.addRow(hint)

    def set_step(self, step: dict[str, Any] | None) -> None:
        self.step = step
        if not step:
            self.show_empty()
            return
        self._building = True
        self._clear()
        self.refresh_context()
        self._line("步骤名称", "name")
        self._check("启用", "enabled")
        self._divider("操作设置")
        getattr(self, f"_build_{step['type']}")()
        self._divider("执行设置")
        self._add_execution_options()
        self.scroll.verticalScrollBar().setValue(0)
        self._building = False

    def refresh_context(self) -> None:
        step = self.step or {}
        kind = STEP_TYPES.get(step.get("type"), "")
        title = step.get("name") or kind or "尚未选择步骤"
        self.context_title.setText(title)
        self.context_title.setToolTip(title if step else "")
        details = [kind] if kind and kind != title else []
        if not step.get("enabled", True):
            details.append("已禁用")
        self.context_kind.setText(" · ".join(details))
        self.context_kind.setVisible(bool(details))

    def _clear(self) -> None:
        while self.form.rowCount():
            self.form.removeRow(0)

    def _divider(self, text: str) -> None:
        label = QLabel(text)
        label.setObjectName("SectionLabel")
        self.form.addRow(label)

    def _emit_changed(self) -> None:
        if not self._building:
            self.changed.emit()

    def _set(self, key: str, value: Any) -> None:
        if self.step is not None:
            self.step[key] = value
            self._emit_changed()

    def _line(self, label: str, key: str, placeholder: str = "") -> QLineEdit:
        edit = QLineEdit(str(self.step.get(key, "") if self.step else ""))
        edit.setPlaceholderText(placeholder)
        edit.textChanged.connect(lambda value: self._set(key, value))
        self.form.addRow(label, edit)
        return edit

    def _spin(self, label: str, key: str, minimum: int, maximum: int) -> QSpinBox:
        widget = QSpinBox()
        widget.setRange(minimum, maximum)
        widget.setValue(int(self.step.get(key, minimum) or 0))
        widget.valueChanged.connect(lambda value: self._set(key, value))
        self.form.addRow(label, widget)
        return widget

    def _double(self, label: str, key: str, minimum: float, maximum: float, suffix: str = "") -> QDoubleSpinBox:
        widget = QDoubleSpinBox()
        widget.setRange(minimum, maximum)
        widget.setDecimals(2)
        widget.setSingleStep(0.1)
        widget.setValue(float(self.step.get(key, minimum) or 0))
        widget.setSuffix(suffix)
        widget.valueChanged.connect(lambda value: self._set(key, value))
        self.form.addRow(label, widget)
        return widget

    def _check(self, label: str, key: str) -> QCheckBox:
        widget = QCheckBox()
        widget.setChecked(bool(self.step.get(key, False)))
        widget.toggled.connect(lambda value: self._set(key, value))
        self.form.addRow(label, widget)
        return widget

    def _combo(self, label: str, key: str, options: list[tuple[str, Any]]) -> QComboBox:
        widget = QComboBox()
        for text, value in options:
            widget.addItem(text, value)
        index = widget.findData(self.step.get(key))
        widget.setCurrentIndex(max(0, index))
        widget.currentIndexChanged.connect(lambda _index: self._set(key, widget.currentData()))
        self.form.addRow(label, widget)
        return widget

    def _text(self, label: str, key: str, placeholder: str = "") -> QTextEdit:
        widget = QTextEdit()
        widget.setMinimumHeight(100)
        widget.setPlaceholderText(placeholder)
        widget.setPlainText(str(self.step.get(key, "")))
        widget.textChanged.connect(lambda: self._set(key, widget.toPlainText()))
        self.form.addRow(label, widget)
        return widget

    def _file_row(self, label: str, key: str, kind: str) -> QLineEdit:
        wrapper = QWidget()
        layout = QHBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        edit = QLineEdit(str(self.step.get(key, "")))
        edit.textChanged.connect(lambda value: self._set(key, value))
        browse = QPushButton("浏览")
        browse.clicked.connect(lambda: self._browse_file(key, kind, edit))
        layout.addWidget(edit, 1)
        layout.addWidget(browse)
        if kind == "image":
            capture = QPushButton("截取")
            capture.clicked.connect(lambda: self.capture_requested.emit("template"))
            layout.addWidget(capture)
        self.form.addRow(label, wrapper)
        return edit

    def _multi_image_row(self, label: str = "候选模板") -> QLineEdit:
        wrapper = QWidget()
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        values = []
        primary = str(self.step.get("image", "")).strip()
        if primary:
            values.append(primary)
        values.extend(str(item) for item in self.step.get("images", []) if str(item).strip() and str(item) not in values)
        edit = QLineEdit("; ".join(values))
        edit.setPlaceholderText("可添加多张不同分辨率的模板")

        def update(text: str) -> None:
            paths = [part.strip() for part in text.replace("；", ";").split(";") if part.strip()]
            self.step["image"] = paths[0] if paths else ""
            self.step["images"] = paths[1:]
            self._emit_changed()

        edit.textChanged.connect(update)
        browse = QPushButton("添加图片")
        browse.clicked.connect(lambda: self._browse_images(edit))
        capture = QPushButton("截取模板")
        capture.clicked.connect(lambda: self.capture_requested.emit("template"))
        preview = QPushButton("预览模板")
        preview.clicked.connect(self.preview_template_requested.emit)
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.addWidget(browse)
        actions.addWidget(capture)
        actions.addWidget(preview)
        layout.addWidget(edit)
        layout.addLayout(actions)
        self.form.addRow(label, wrapper)
        return edit

    def _browse_images(self, edit: QLineEdit) -> None:
        start = str(self._project_dir() or Path.home())
        paths, _ = QFileDialog.getOpenFileNames(self, "选择候选模板", start, "图片 (*.png *.jpg *.jpeg *.bmp)")
        if not paths:
            return
        project_dir = self._project_dir()
        current = [part.strip() for part in edit.text().replace("；", ";").split(";") if part.strip()]
        for path in paths:
            value = project_relative_path(project_dir, path) if project_dir else path
            if value not in current:
                current.append(value)
        edit.setText("; ".join(current))

    def _region(self, label: str = "屏幕范围") -> QLineEdit:
        wrapper = QWidget()
        layout = QHBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        region = self.step.get("region")
        value = ",".join(str(item) for item in region) if region else ""
        edit = QLineEdit(value)
        edit.setPlaceholderText("留空表示全屏，或 x,y,宽度,高度")

        def update(text: str) -> None:
            if not text.strip():
                self._set("region", None)
                return
            try:
                self._set("region", list(parse_region(text) or []))
            except ValueError:
                pass

        edit.textChanged.connect(update)
        pick = QPushButton("框选")
        pick.clicked.connect(lambda: self.capture_requested.emit("region"))
        layout.addWidget(edit, 1)
        layout.addWidget(pick)
        self.form.addRow(label, wrapper)
        return edit

    def _browse_file(self, key: str, kind: str, edit: QLineEdit) -> None:
        if kind == "directory":
            path = QFileDialog.getExistingDirectory(self, "选择工作目录", str(self._project_dir() or Path.home()))
            if path:
                edit.setText(path)
            return
        filters = {
            "image": "图片 (*.png *.jpg *.jpeg *.bmp)",
            "application": "应用程序 (*.exe *.com *.bat *.cmd *.lnk);;所有文件 (*)" if sys.platform == "win32" else "应用程序 (*)",
        }.get(kind, "Excel 工作簿 (*.xlsx)")
        start = str(self._project_dir() or Path.home())
        path, _ = QFileDialog.getOpenFileName(self, "选择文件", start, filters)
        if path:
            project_dir = self._project_dir()
            edit.setText(project_relative_path(project_dir, path) if project_dir else path)

    def _add_execution_options(self) -> None:
        self._double("执行前等待", "before_wait", 0, 3600, " 秒")
        self._double("执行后等待", "after_wait", 0, 3600, " 秒")
        self._spin("失败重试", "retries", 0, 20)
        self._combo("最终失败时", "on_error", list((text, value) for value, text in ERROR_POLICIES.items()))

    def _build_click(self) -> None:
        choices = QWidget()
        choice_layout = QHBoxLayout(choices)
        choice_layout.setContentsMargins(0, 0, 0, 0)
        fixed = QRadioButton("固定坐标")
        image = QRadioButton("模板图片")
        mode = self.step.get("target_mode", "fixed")
        fixed.setChecked(mode == "fixed")
        image.setChecked(mode == "image")
        choice_layout.addWidget(fixed)
        choice_layout.addWidget(image)
        choice_layout.addStretch()
        fixed.toggled.connect(lambda checked: self._change_click_mode("fixed") if checked else None)
        image.toggled.connect(lambda checked: self._change_click_mode("image") if checked else None)
        self.form.addRow("定位方式", choices)
        if mode == "fixed":
            self._spin("X 坐标", "x", -100000, 100000)
            self._spin("Y 坐标", "y", -100000, 100000)
            position = QPushButton("开始坐标拾取（3 秒倒计时）")
            position.setObjectName("CoordinateButton")
            position.clicked.connect(self.position_requested.emit)
            self.form.addRow("坐标拾取", position)
        else:
            self._multi_image_row()
            self._region()
            self._double("识别相似度", "confidence", 0.1, 1.0)
            self._spin("水平偏移", "offset_x", -5000, 5000)
            self._spin("垂直偏移", "offset_y", -5000, 5000)
            test = QPushButton("测试识别并预览匹配框")
            test.clicked.connect(self.test_image_requested.emit)
            self.form.addRow("识别测试", test)
        self._spin("点击次数", "clicks", 1, 3)
        self._combo("鼠标按键", "button", [("左键", "left"), ("右键", "right"), ("中键", "middle")])
        self._double("点击间隔", "interval", 0, 10, " 秒")

    def _build_launch_app(self) -> None:
        self._file_row("应用程序", "application_path", "application")
        self._line("启动参数", "arguments", "可选，支持 {{变量名}}")
        self._file_row("工作目录", "working_directory", "directory")
        self._line("Linux 程序", "application_path_linux", "可选，例如 /usr/bin/firefox")
        self._line("Linux 参数", "arguments_linux", "留空则不传参数")
        self._line("macOS 程序", "application_path_macos", "可选，例如 /Applications/Safari.app")
        self._line("macOS 参数", "arguments_macos", "留空则不传参数")

    def _change_click_mode(self, mode: str) -> None:
        if self.step and self.step.get("target_mode") != mode:
            self.step["target_mode"] = mode
            self._emit_changed()
            self.set_step(self.step)

    def _build_text(self) -> None:
        self._text("输入内容", "text", "支持中文及 {{Excel列名}} 变量")
        self._check("输入前全选并清空", "clear_first")
        self._check("输入后按 Enter", "press_enter")

    def _build_hotkey(self) -> None:
        self._line("按键组合", "keys", "例如 ctrl+shift+s")

    def _build_wait(self) -> None:
        self._double("等待时间", "seconds", 0, 86400, " 秒")

    def _build_screenshot(self) -> None:
        self._combo("截图范围", "capture_mode", [("全屏", "full"), ("指定区域", "region")])
        self._region()
        self._line("文件名", "filename", "例如 第{{循环.行号}}行_{{时间}}.png")

    def _build_image_check(self) -> None:
        self._multi_image_row()
        self._region()
        self._double("识别相似度", "confidence", 0.1, 1.0)
        test = QPushButton("测试识别并预览匹配框")
        test.clicked.connect(self.test_image_requested.emit)
        self.form.addRow("识别测试", test)
        hint = QLabel("请在左侧流程树中选择“找到”或“未找到”分支，再向分支添加步骤。")
        hint.setWordWrap(True)
        self.form.addRow(hint)

    def _build_image_wait(self) -> None:
        self._multi_image_row()
        self._combo("等待条件", "condition", [("等待图片出现", "appear"), ("等待图片消失", "disappear")])
        self._region()
        self._double("识别相似度", "confidence", 0.1, 1.0)
        self._double("最长等待", "timeout", 0, 86400, " 秒")
        self._double("检查间隔", "interval", 0.1, 60, " 秒")
        test = QPushButton("测试识别并预览匹配框")
        test.clicked.connect(self.test_image_requested.emit)
        self.form.addRow("识别测试", test)

    def _build_loop(self) -> None:
        source = self._combo(
            "数据来源",
            "source_mode",
            [("本地 Excel", "excel"), ("局域网协同任务库", "collaboration")],
        )
        source.currentIndexChanged.connect(lambda _index: self.set_step(self.step))
        if self.step.get("source_mode", "excel") == "collaboration":
            batches = self._collaboration_batches()
            selector = QComboBox()
            selector.addItem("请选择任务批次", "")
            for batch in batches:
                selector.addItem(str(batch.get("name", batch.get("id", ""))), str(batch.get("id", "")))
            current = str(self.step.get("batch_id", ""))
            if current and selector.findData(current) < 0:
                selector.addItem(f"当前批次（{current}）", current)
            selector.setCurrentIndex(max(0, selector.findData(current)))
            selector.currentIndexChanged.connect(lambda _index: self._set("batch_id", selector.currentData()))
            self.form.addRow("任务批次", selector)
            required = self._line("必填结果列", "required_result_column", "如缴费状态，留空不检查")
            required.setToolTip("本行必须通过“Excel 写入”写入该列且内容非空，否则报错并退回队列。仅用于可安全重试的任务。")
            manage = QPushButton("打开协同管理与数据导入")
            manage.clicked.connect(self.collaboration_requested.emit)
            self.form.addRow("数据管理", manage)
            hint = QLabel("每台电脑从主电脑原子领取不同数据；写入步骤会保存到数据库结果字段。")
        else:
            self._file_row("Excel 文件", "excel_file", "excel")
            self._line("工作表", "sheet", "留空使用当前活动工作表")
            self._spin("表头行", "header_row", 1, 1048576)
            self._spin("开始/续跑行", "start_row", 1, 1048576)
            self._spin("结束行", "end_row", 0, 1048576)
            columns = QLineEdit("，".join(str(item) for item in self.step.get("columns", [])))
            columns.setPlaceholderText("列名用逗号分隔；留空读取全部列")
            columns.textChanged.connect(
                lambda text: self._set(
                    "columns", [part.strip() for part in text.replace("，", ",").split(",") if part.strip()]
                )
            )
            self.form.addRow("读取列", columns)
            self._check("空数据行自动跳过", "skip_empty")
            preview = QPushButton("预览 Excel 与列名")
            preview.clicked.connect(self.preview_excel_requested.emit)
            self.form.addRow("数据检查", preview)
            hint = QLabel("选中左侧的 Excel 循环步骤后添加操作，即可把步骤放入循环内部。")
        hint.setWordWrap(True)
        self.form.addRow(hint)

    def _build_excel_write(self) -> None:
        self._line("写入列", "column", "列不存在时自动创建")
        self._line("写入内容", "value", "支持 {{列名}} 变量")
        hint = QLabel("本地模式写入当前 Excel 行；协同模式写入当前数据库任务的结果字段。")
        hint.setWordWrap(True)
        self.form.addRow(hint)

    def _build_ocr(self) -> None:
        self._region("OCR 屏幕范围")
        self._line("保存到变量", "variable_name", "例如 OCR结果")
        self._line("必须包含文字", "contains_text", "可留空；支持 {{变量}}")
        self._check("使用原版检测尺寸", "ocr_original_scale")
        hint = QLabel("默认快速识别，局部截图识别不稳时自动复查。小字、密集表格或需要保留旧版分行时，可勾选原版尺寸。结果通过 {{OCR结果}} 使用。")
        hint.setWordWrap(True)
        self.form.addRow(hint)

    def _build_breakpoint(self) -> None:
        hint = QLabel("流程运行到这里时会暂停并恢复主窗口。确认当前状态后，可点击“继续运行”或按 F8 从下一步继续；按 F9 停止。")
        hint.setWordWrap(True)
        hint.setObjectName("BreakpointHint")
        self.form.addRow(hint)

    def _build_note(self) -> None:
        self._text("说明", "content")


class ProjectSettingsDialog(QDialog):
    def __init__(self, project: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("项目设置")
        self.setMinimumWidth(520)
        layout = QFormLayout(self)
        self.name = QLineEdit(str(project.get("name", "")))
        self.countdown = QSpinBox()
        self.countdown.setRange(0, 30)
        self.countdown.setSuffix(" 秒")
        self.countdown.setValue(int(project.get("settings", {}).get("countdown", 3)))
        self.window_title = QLineEdit(str(project.get("settings", {}).get("target_window_title", "")))
        self.window_title.setPlaceholderText("留空表示不检查")
        self.error_shot = QCheckBox()
        self.error_shot.setChecked(bool(project.get("settings", {}).get("auto_error_screenshot", True)))
        self.restore_clipboard = QCheckBox()
        self.restore_clipboard.setChecked(bool(project.get("settings", {}).get("restore_clipboard", True)))
        self.sensitive_columns = QLineEdit(
            "，".join(str(item) for item in project.get("settings", {}).get("sensitive_columns", []))
        )
        self.sensitive_columns.setPlaceholderText("例如 手机号，身份证号")
        self.mask_keep_last = QSpinBox()
        self.mask_keep_last.setRange(0, 20)
        self.mask_keep_last.setValue(int(project.get("settings", {}).get("mask_keep_last", 4)))
        self.schedule_enabled = QCheckBox("启用运行时段限制（仅手动开始）")
        self.schedule_enabled.setChecked(bool(project.get("settings", {}).get("schedule_enabled", False)))
        self.schedule_table = QTableWidget(0, 2)
        self.schedule_table.setHorizontalHeaderLabels(["开始时间", "结束时间"])
        self.schedule_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.schedule_table.verticalHeader().hide()
        self.schedule_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.schedule_table.setMinimumHeight(120)
        for window in project.get("settings", {}).get("schedule_windows", []):
            self.add_schedule_window_row(str(window.get("start", "09:00")), str(window.get("end", "17:00")))
        schedule_box = QWidget()
        schedule_layout = QVBoxLayout(schedule_box)
        schedule_layout.setContentsMargins(0, 0, 0, 0)
        schedule_layout.addWidget(self.schedule_table)
        schedule_buttons = QHBoxLayout()
        add_schedule = QPushButton("添加时段")
        add_schedule.clicked.connect(lambda: self.add_schedule_window_row())
        remove_schedule = QPushButton("删除所选时段")
        remove_schedule.clicked.connect(self.remove_schedule_window_rows)
        schedule_buttons.addWidget(add_schedule)
        schedule_buttons.addWidget(remove_schedule)
        schedule_buttons.addStretch()
        schedule_layout.addLayout(schedule_buttons)
        schedule_hint = QLabel("可设置多个每日时段；结束时间早于开始时间时按跨午夜处理。")
        schedule_hint.setWordWrap(True)
        schedule_layout.addWidget(schedule_hint)
        layout.addRow("项目名称", self.name)
        layout.addRow("运行倒计时", self.countdown)
        layout.addRow("目标窗口标题包含", self.window_title)
        layout.addRow("错误时自动截图", self.error_shot)
        layout.addRow("输入后恢复剪贴板", self.restore_clipboard)
        layout.addRow("日志脱敏列", self.sensitive_columns)
        layout.addRow("脱敏保留末尾", self.mask_keep_last)
        layout.addRow("定时运行", self.schedule_enabled)
        layout.addRow("每日运行时段", schedule_box)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("应用")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def add_schedule_window_row(self, start: str = "09:00", end: str = "17:00") -> None:
        row = self.schedule_table.rowCount()
        self.schedule_table.insertRow(row)
        for column, value in enumerate((start, end)):
            editor = QTimeEdit()
            editor.setDisplayFormat("HH:mm")
            parsed = QTime.fromString(value, "HH:mm")
            editor.setTime(parsed if parsed.isValid() else QTime(9 if column == 0 else 17, 0))
            self.schedule_table.setCellWidget(row, column, editor)

    def remove_schedule_window_rows(self) -> None:
        rows = sorted({index.row() for index in self.schedule_table.selectedIndexes()}, reverse=True)
        if not rows and self.schedule_table.currentRow() >= 0:
            rows = [self.schedule_table.currentRow()]
        for row in rows:
            self.schedule_table.removeRow(row)

    def apply(self, project: dict[str, Any]) -> None:
        project["name"] = self.name.text().strip() or "未命名流程"
        settings = project.setdefault("settings", {})
        settings["countdown"] = self.countdown.value()
        settings["target_window_title"] = self.window_title.text().strip()
        settings["auto_error_screenshot"] = self.error_shot.isChecked()
        settings["restore_clipboard"] = self.restore_clipboard.isChecked()
        settings["sensitive_columns"] = [
            part.strip()
            for part in self.sensitive_columns.text().replace("，", ",").split(",")
            if part.strip()
        ]
        settings["mask_keep_last"] = self.mask_keep_last.value()
        settings["schedule_enabled"] = self.schedule_enabled.isChecked()
        settings["schedule_windows"] = [
            {
                "start": self.schedule_table.cellWidget(row, 0).time().toString("HH:mm"),
                "end": self.schedule_table.cellWidget(row, 1).time().toString("HH:mm"),
            }
            for row in range(self.schedule_table.rowCount())
        ]


class ProjectQueueDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("多流程安全队列")
        self.resize(620, 360)
        layout = QVBoxLayout(self)
        hint = QLabel("键鼠自动化共用一套鼠标键盘，因此多个项目将按顺序运行，避免并行点击错位。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.list = QListWidget()
        layout.addWidget(self.list)
        controls = QHBoxLayout()
        add = QPushButton("添加项目")
        add.clicked.connect(self._add_project)
        remove = QPushButton("移除所选")
        remove.clicked.connect(lambda: self.list.takeItem(self.list.currentRow()))
        controls.addWidget(add)
        controls.addWidget(remove)
        controls.addStretch()
        layout.addLayout(controls)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("开始队列")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _add_project(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "选择包含 project.json 的项目目录", str(Path.home()))
        if directory and (Path(directory) / PROJECT_FILE).exists():
            existing = [self.list.item(index).text() for index in range(self.list.count())]
            if directory not in existing:
                self.list.addItem(directory)
        elif directory:
            QMessageBox.warning(self, "项目无效", "所选目录中没有 project.json。")

    def project_paths(self) -> list[Path]:
        return [Path(self.list.item(index).text()) for index in range(self.list.count())]


class RecentProjectsDialog(QDialog):
    remove_requested = Signal(str)

    def __init__(self, records: list[dict[str, str]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.action = ""
        self.setWindowTitle("项目管理")
        self.resize(720, 460)
        layout = QVBoxLayout(self)
        title = QLabel("最近打开的项目")
        title.setObjectName("RecentTitle")
        hint = QLabel("选择历史项目继续编辑，或新建、浏览其他项目。项目改动会自动保存。")
        hint.setObjectName("RecentHint")
        self.list = QListWidget()
        self.list.setObjectName("RecentProjectList")
        for record in records:
            path = Path(record["path"])
            state = "" if (path / PROJECT_FILE).exists() else "  ｜  文件不存在"
            opened = record.get("opened_at", "").replace("T", " ")
            item = QListWidgetItem(f"{record.get('name', path.name)}{state}\n{path}  ｜  最近打开：{opened}")
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            item.setToolTip(str(path))
            self.list.addItem(item)
        if self.list.count():
            self.list.setCurrentRow(0)
        else:
            empty = QListWidgetItem("暂无历史项目\n可点击下方“新建项目”或“浏览打开”开始。")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.list.addItem(empty)
        self.list.itemDoubleClicked.connect(lambda _item: self._choose("recent"))
        layout.addWidget(title)
        layout.addWidget(hint)
        layout.addWidget(self.list, 1)

        buttons = QHBoxLayout()
        remove = QPushButton("移除记录")
        remove.clicked.connect(self._remove_selected)
        new = QPushButton("新建项目")
        new.clicked.connect(lambda: self._choose("new"))
        browse = QPushButton("浏览打开")
        browse.clicked.connect(lambda: self._choose("browse"))
        open_selected = QPushButton("打开所选")
        open_selected.setObjectName("RunButton")
        open_selected.clicked.connect(lambda: self._choose("recent"))
        close = QPushButton("关闭")
        close.clicked.connect(self.reject)
        buttons.addWidget(remove)
        buttons.addStretch()
        buttons.addWidget(new)
        buttons.addWidget(browse)
        buttons.addWidget(open_selected)
        buttons.addWidget(close)
        layout.addLayout(buttons)

    def selected_path(self) -> Path | None:
        item = self.list.currentItem()
        value = item.data(Qt.ItemDataRole.UserRole) if item else None
        return Path(str(value)) if value else None

    def _choose(self, action: str) -> None:
        if action != "recent" or self.selected_path():
            self.action = action
            self.accept()

    def _remove_selected(self) -> None:
        path = self.selected_path()
        if path:
            self.remove_requested.emit(str(path))
            self.list.takeItem(self.list.currentRow())


class CollaborationDialog(QDialog):
    def __init__(self, window: "MainWindow") -> None:
        super().__init__(window)
        self.window = window
        self.discovered: list[dict[str, Any]] = []
        self.setWindowTitle("局域网协同管理")
        self.resize(760, 620)
        outer = QVBoxLayout(self)
        title = QLabel("主副电脑协同")
        title.setObjectName("CollaborationTitle")
        subtitle = QLabel("主电脑保管任务数据并分配不同记录，主电脑也可以参与执行。")
        subtitle.setObjectName("CollaborationSubtitle")
        outer.addWidget(title)
        outer.addWidget(subtitle)

        node_bar = QFrame()
        node_bar.setObjectName("NodeBar")
        node_layout = QHBoxLayout(node_bar)
        node_layout.setContentsMargins(16, 10, 16, 10)
        self.node_status = QLabel("●  尚未配置协同角色")
        self.node_status.setObjectName("NodeStatus")
        node_layout.addWidget(self.node_status)
        node_layout.addStretch()
        self.task_status = QLabel("待处理 —｜执行中 —｜已完成 —")
        self.task_status.setObjectName("TaskStatus")
        node_layout.addWidget(self.task_status)
        outer.addWidget(node_bar)

        role_row = QHBoxLayout()
        role_row.addWidget(QLabel("本机角色"))
        self.role = QComboBox()
        self.role.addItem("尚未配置", "none")
        self.role.addItem("仅本机使用（不启用协同）", "local")
        self.role.addItem("主电脑（服务、管理并可执行）", "main")
        self.role.addItem("副电脑（领取并执行任务）", "secondary")
        role = str(window.settings.value("collaboration/role", "none"))
        self.role.setCurrentIndex(max(0, self.role.findData(role)))
        if sys.platform != "win32" or window.secondary_profile:
            self.role.setEnabled(False)
            if role in ("local", "none"):
                install = QPushButton("配置主副电脑")
                install.clicked.connect(self._install_collaboration)
                role_row.addWidget(install)
        self.role.currentIndexChanged.connect(self._role_changed)
        role_row.addWidget(self.role, 1)
        outer.addLayout(role_row)

        self.pages = QStackedWidget()
        self.pages.addWidget(self._empty_page())
        self.pages.addWidget(self._main_page())
        self.pages.addWidget(self._secondary_page())
        outer.addWidget(self.pages, 1)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        footer = QHBoxLayout()
        footer.addStretch()
        footer.addWidget(close)
        outer.addLayout(footer)
        self._role_changed()

    def _empty_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        hint = QLabel("请选择本机角色。第一台电脑选择“主电脑”，其余电脑选择“副电脑”。")
        hint.setObjectName("EmptyHint")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addStretch()
        return page

    def _main_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 12, 0, 0)
        form = QFormLayout()
        try:
            saved_dsn = unprotect_secret(str(self.window.settings.value("collaboration/dsn", "")))
        except Exception:
            saved_dsn = ""
        self.dsn = QLineEdit(saved_dsn)
        self.dsn.hide()
        self.database_status = QLabel("已自动配置" if saved_dsn else "安装配置未完成，请重新运行安装包并选择“主电脑”")
        self.database_status.setStyleSheet("color: #333333; font-weight: 700;")
        self.service_port = QSpinBox()
        self.service_port.setRange(1024, 65535)
        self.service_port.setValue(int(self.window.settings.value("collaboration/port", SERVICE_PORT)))
        self.service_port.hide()
        self.main_participates = QCheckBox("允许主电脑领取并执行任务")
        self.main_participates.setChecked(
            str(self.window.settings.value("collaboration/main_participates", "true")).lower() == "true"
        )
        self.max_secondaries = QSpinBox()
        self.max_secondaries.setRange(0, MAX_SECONDARIES)
        self.max_secondaries.setSuffix(" 台")
        self.max_secondaries.setValue(
            int(self.window.settings.value("collaboration/max_secondaries", DEFAULT_MAX_SECONDARIES))
        )
        self.max_secondaries.setToolTip("允许配对且启用的副电脑数量；主电脑不占名额")
        form.addRow("数据库", self.database_status)
        form.addRow("主电脑参与执行", self.main_participates)
        form.addRow("允许副电脑数量", self.max_secondaries)
        layout.addLayout(form)
        actions = QHBoxLayout()
        start = QPushButton("检查并启动协同服务")
        start.setObjectName("RunButton")
        start.clicked.connect(lambda: self._start_main())
        pairing = QPushButton("生成副电脑配对码")
        pairing.clicked.connect(self._pairing_code)
        actions.addWidget(start)
        actions.addWidget(pairing)
        actions.addStretch()
        layout.addLayout(actions)
        self.pairing_label = QLabel("配对码：尚未生成")
        self.pairing_label.setObjectName("PairingCode")
        layout.addWidget(self.pairing_label)

        data_title = QLabel("任务数据")
        data_title.setObjectName("SectionLabel")
        layout.addWidget(data_title)
        data_form = QFormLayout()
        excel_wrapper = QWidget()
        excel_layout = QHBoxLayout(excel_wrapper)
        excel_layout.setContentsMargins(0, 0, 0, 0)
        self.import_file = QLineEdit()
        browse = QPushButton("选择 Excel")
        browse.clicked.connect(self._browse_import)
        excel_layout.addWidget(self.import_file, 1)
        excel_layout.addWidget(browse)
        self.batch_name = QLineEdit()
        self.batch_name.setPlaceholderText("例如 2026年8月医保查询")
        self.key_columns = QLineEdit()
        self.key_columns.setPlaceholderText("例如 身份证号，缴费月份")
        self.batch_selector = QComboBox()
        self.batch_selector.currentIndexChanged.connect(self._refresh_stats)
        data_form.addRow("Excel 文件", excel_wrapper)
        data_form.addRow("任务批次名称", self.batch_name)
        data_form.addRow("数据唯一键", self.key_columns)
        data_form.addRow("当前任务批次", self.batch_selector)
        layout.addLayout(data_form)
        data_actions = QHBoxLayout()
        import_button = QPushButton("导入或更新任务")
        import_button.clicked.connect(self._import_excel)
        export_button = QPushButton("导出数据库数据为 Excel")
        export_button.clicked.connect(self._export_excel)
        publish_button = QPushButton("发布当前项目")
        publish_button.clicked.connect(self._publish_project)
        review_button = QPushButton("处理待确认任务")
        review_button.clicked.connect(self._requeue_review)
        refresh = QPushButton("刷新状态")
        refresh.clicked.connect(self._load_batches)
        data_actions.addWidget(import_button)
        data_actions.addWidget(export_button)
        data_actions.addWidget(publish_button)
        data_actions.addWidget(review_button)
        data_actions.addWidget(refresh)
        data_actions.addStretch()
        layout.addLayout(data_actions)
        self.main_message = QLabel("请先检查并启动协同服务。")
        self.main_message.setWordWrap(True)
        self.main_message.setObjectName("CollaborationMessage")
        layout.addWidget(self.main_message)
        layout.addStretch()
        return page

    def _secondary_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 12, 0, 0)
        search_row = QHBoxLayout()
        search = QPushButton("搜索局域网主电脑")
        search.setObjectName("RunButton")
        search.clicked.connect(self._discover)
        search_row.addWidget(search)
        search_row.addStretch()
        layout.addLayout(search_row)
        self.server_list = QListWidget()
        self.server_list.setObjectName("ServerList")
        layout.addWidget(self.server_list, 1)
        form = QFormLayout()
        self.computer_name = QLineEdit(socket.gethostname())
        self.pair_code = QLineEdit()
        self.pair_code.setMaxLength(6)
        self.pair_code.setPlaceholderText("输入主电脑显示的 6 位配对码")
        form.addRow("本机名称", self.computer_name)
        form.addRow("配对码", self.pair_code)
        layout.addLayout(form)
        pair = QPushButton("使用密钥连接主电脑")
        pair.clicked.connect(self._pair_secondary)
        layout.addWidget(pair)
        project_label = QLabel("主电脑发布的项目")
        project_label.setObjectName("SectionLabel")
        layout.addWidget(project_label)
        self.project_list = QListWidget()
        self.project_list.setMaximumHeight(130)
        layout.addWidget(self.project_list)
        project_actions = QHBoxLayout()
        refresh_projects = QPushButton("刷新项目")
        refresh_projects.clicked.connect(self._load_projects)
        download_project = QPushButton("下载并打开所选项目")
        download_project.clicked.connect(self._download_project)
        project_actions.addWidget(refresh_projects)
        project_actions.addWidget(download_project)
        project_actions.addStretch()
        layout.addLayout(project_actions)
        self.secondary_message = QLabel("搜索主电脑后完成一次配对，后续将自动连接。")
        self.secondary_message.setObjectName("CollaborationMessage")
        self.secondary_message.setWordWrap(True)
        layout.addWidget(self.secondary_message)
        return page

    def _install_collaboration(self) -> None:
        from posix_setup import setup_on_open

        if setup_on_open(self.window.settings, explicit=True):
            self.accept()
            QTimer.singleShot(0, lambda: CollaborationDialog(self.window).exec())

    def _role_changed(self) -> None:
        role = str(self.role.currentData())
        self.window.settings.setValue("collaboration/role", role)
        self.pages.setCurrentIndex({"none": 0, "local": 0, "main": 1, "secondary": 2}.get(role, 0))
        labels = {
            "none": "●  尚未配置协同角色",
            "local": "●  本机独立运行｜未启用局域网协同",
            "main": "●  本机是主电脑｜协同服务待检查",
            "secondary": "●  本机是副电脑｜等待连接主电脑",
        }
        self.node_status.setText(labels.get(role, labels["none"]))
        if role == "main":
            if self.dsn.text().strip():
                QTimer.singleShot(0, lambda: self._start_main(silent=True))
        elif role == "secondary":
            if str(self.window.settings.value("collaboration/worker_id", "")):
                self._check_secondary()
            else:
                QTimer.singleShot(0, self._discover)

    def _start_main(self, silent: bool = False) -> None:
        try:
            if not self.dsn.text().strip():
                raise RuntimeError("主电脑数据库尚未自动配置，请重新运行安装包并选择“主电脑”。无需手动填写任何连接内容。")
            self.window.configure_main_collaboration(
                self.dsn.text().strip(),
                self.service_port.value(),
                self.main_participates.isChecked(),
                self.max_secondaries.value(),
            )
            self.node_status.setText("●  主电脑协同服务运行正常")
            self.main_message.setText(
                f"数据库、加密连接和任务服务均已就绪｜允许 {self.max_secondaries.value()} 台副电脑"
            )
            self._load_batches(silent=True)
        except Exception as exc:
            self.main_message.setText(str(exc))
            if not silent:
                QMessageBox.critical(self, "协同服务启动失败", str(exc))

    def _pairing_code(self) -> None:
        try:
            code = self.window.main_admin_client().new_pairing_code()
            self.pairing_label.setText(f"配对码：{code}（5 分钟内有效，仅可使用一次）")
        except Exception as exc:
            QMessageBox.warning(self, "无法生成配对码", str(exc))

    def _browse_import(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择需要导入的 Excel", str(Path.home()), "Excel 工作簿 (*.xlsx)")
        if path:
            self.import_file.setText(path)
            if not self.batch_name.text().strip():
                self.batch_name.setText(Path(path).stem)

    def _import_excel(self) -> None:
        try:
            keys = [part.strip() for part in self.key_columns.text().replace("，", ",").split(",") if part.strip()]
            result = self.window.import_collaboration_excel(
                self.import_file.text().strip(), self.batch_name.text().strip(), keys
            )
            self.main_message.setText(
                f"导入完成｜新增 {result['added']}｜更新 {result['updated']}｜忽略 {result['ignored']}"
            )
            self._load_batches(silent=True, select_id=result["batch_id"])
            step = self.window.inspector.step
            if step and step.get("type") == "loop" and step.get("source_mode") == "collaboration":
                step["batch_id"] = result["batch_id"]
                self.window.mark_dirty()
                self.window.inspector.set_step(step)
        except Exception as exc:
            QMessageBox.warning(self, "导入失败", str(exc))

    def _export_excel(self) -> None:
        batch_id = str(self.batch_selector.currentData() or "")
        if not batch_id:
            QMessageBox.information(self, "请选择批次", "请先选择需要导出的任务批次。")
            return
        target, _ = QFileDialog.getSaveFileName(
            self, "导出数据库任务", str(Path.home() / f"任务导出_{datetime.now():%Y%m%d_%H%M%S}.xlsx"), "Excel 工作簿 (*.xlsx)"
        )
        if not target:
            return
        try:
            exported = self.window.export_collaboration_excel(batch_id, target)
            self.main_message.setText(f"已导出：{exported}")
        except Exception as exc:
            QMessageBox.warning(self, "导出失败", str(exc))

    def _publish_project(self) -> None:
        try:
            project = self.window.publish_collaboration_project()
            self.main_message.setText(f"项目“{project['name']}”已发布，副电脑可立即同步。")
        except Exception as exc:
            QMessageBox.warning(self, "发布失败", str(exc))

    def _requeue_review(self) -> None:
        batch_id = str(self.batch_selector.currentData() or "")
        if not batch_id:
            QMessageBox.information(self, "请选择批次", "请先选择需要处理的任务批次。")
            return
        answer = QMessageBox.question(
            self,
            "重新执行待确认任务",
            "只有确认业务系统中尚未提交后，才应重新执行。是否将该批次全部待确认任务恢复为待处理？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        count = self.window.requeue_collaboration_review(batch_id)
        self.main_message.setText(f"已将 {count} 条待确认任务恢复为待处理。")
        self._refresh_stats()

    def _load_batches(self, _checked: bool = False, silent: bool = False, select_id: str = "") -> None:
        try:
            batches = self.window.list_collaboration_batches()
            current = select_id or str(self.batch_selector.currentData() or "")
            self.batch_selector.blockSignals(True)
            self.batch_selector.clear()
            self.batch_selector.addItem("请选择任务批次", "")
            for batch in batches:
                self.batch_selector.addItem(str(batch.get("name", batch.get("id", ""))), str(batch.get("id", "")))
            self.batch_selector.setCurrentIndex(max(0, self.batch_selector.findData(current)))
            self.batch_selector.blockSignals(False)
            self._refresh_stats()
        except Exception as exc:
            if not silent:
                QMessageBox.warning(self, "无法读取任务批次", str(exc))

    def _refresh_stats(self) -> None:
        batch_id = str(self.batch_selector.currentData() or "")
        if not batch_id:
            self.task_status.setText("待处理 —｜执行中 —｜已完成 —")
            return
        try:
            stats = self.window.collaboration_client().stats(batch_id)
            self.task_status.setText(
                f"待处理 {stats['pending']}｜执行中 {stats['running']}｜已完成 {stats['completed']}｜待确认 {stats['review']}"
            )
        except Exception:
            self.task_status.setText("任务状态暂不可用")

    def _discover(self) -> None:
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self.discovered = discover_coordinators()
        finally:
            QApplication.restoreOverrideCursor()
        self.server_list.clear()
        for index, server in enumerate(self.discovered):
            item = QListWidgetItem(
                f"{server.get('name', '主电脑')}\n{server['address']}:{server['port']}  ｜  证书 {server.get('fingerprint', '')[:12]}…"
            )
            item.setData(Qt.ItemDataRole.UserRole, index)
            self.server_list.addItem(item)
        if self.server_list.count():
            self.server_list.setCurrentRow(0)
            self.secondary_message.setText(f"找到 {self.server_list.count()} 台主电脑，请输入配对码。")
        else:
            self.secondary_message.setText("未发现主电脑。请确认处于同一局域网，或检查主电脑防火墙。")

    def _pair_secondary(self) -> None:
        item = self.server_list.currentItem()
        if not item:
            QMessageBox.information(self, "请选择主电脑", "请先搜索并选择主电脑。")
            return
        server = self.discovered[int(item.data(Qt.ItemDataRole.UserRole))]
        try:
            self.window.pair_secondary(server, self.pair_code.text().strip(), self.computer_name.text().strip())
            self.node_status.setText(f"●  已连接主电脑 {server.get('name', '')}")
            self.secondary_message.setText("密钥配对成功，后续启动会自动连接。")
            self._load_projects()
        except Exception as exc:
            QMessageBox.warning(self, "连接失败", str(exc))

    def _check_secondary(self) -> None:
        try:
            client = self.window.collaboration_client()
            # /health 允许匿名访问，不能据此判断当前副电脑是否仍有权限。
            client.stats()
            self.node_status.setText(f"●  副电脑已连接主电脑 {client.host}")
            self.secondary_message.setText("连接正常，可以同步项目。")
        except Exception as exc:
            self.node_status.setText("●  副电脑未连接主电脑")
            self.secondary_message.setText(str(exc))

    def _load_projects(self) -> None:
        try:
            projects = self.window.collaboration_client().list_projects()
            self.project_list.clear()
            for project in projects:
                item = QListWidgetItem(f"{project['name']}\n更新：{str(project.get('updated_at', '')).replace('T', ' ')[:19]}")
                item.setData(Qt.ItemDataRole.UserRole, project)
                self.project_list.addItem(item)
            if self.project_list.count():
                self.project_list.setCurrentRow(0)
            self.secondary_message.setText(f"主电脑已发布 {len(projects)} 个项目。")
        except Exception as exc:
            QMessageBox.warning(self, "无法读取项目", str(exc))

    def _download_project(self) -> None:
        item = self.project_list.currentItem()
        if not item:
            QMessageBox.information(self, "请选择项目", "请先刷新并选择需要下载的项目。")
            return
        try:
            project = item.data(Qt.ItemDataRole.UserRole)
            self.window.download_collaboration_project(project)
            self.accept()
        except Exception as exc:
            QMessageBox.warning(self, "项目同步失败", str(exc))


class WorkspaceDock(QDockWidget):
    def __init__(self, title: str, name: str, width: int, workspace: QMainWindow) -> None:
        super().__init__(title, workspace)
        self.setObjectName(name)
        self.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea)
        self.setFeatures(QDockWidget.DockWidgetFeature.DockWidgetClosable | QDockWidget.DockWidgetFeature.DockWidgetMovable)
        self.expanded_width = width
        self.view_action = QAction(title, self)
        self.view_action.setCheckable(True)
        self.view_action.setChecked(True)
        self.view_action.triggered.connect(self.set_panel_visible)
        self.animation = QVariantAnimation(self)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.valueChanged.connect(self.setFixedWidth)
        self.animation.finished.connect(self.finish_transition)

    def closeEvent(self, event: QCloseEvent) -> None:
        event.ignore()
        self.set_panel_visible(False)

    def set_panel_visible(self, visible: bool) -> None:
        transitioning = self.animation.state() == QVariantAnimation.State.Running
        if not transitioning and visible == (not self.isHidden()):
            return
        if not transitioning and not self.isHidden():
            self.expanded_width = self.width()
        self.animation.stop()
        self.view_action.setChecked(visible)
        duration = self._animation_duration()
        if duration <= 0 or not self.window().isVisible():
            self.finish_transition()
            return
        start_width = 1 if self.isHidden() else self.width()
        flow = self.parentWidget().centralWidget()
        target_width = min(self.expanded_width, flow.width() + start_width - flow.minimumWidth())
        self.setFixedWidth(start_width)
        self.show()
        self.animation.setDuration(min(duration, 180))
        self.animation.setStartValue(start_width)
        self.animation.setEndValue(max(1, target_width) if visible else 1)
        self.animation.start()

    def _animation_duration(self) -> int:
        if sys.platform == "win32":
            enabled = ctypes.c_int(1)
            spi_get_client_area_animation = 0x1042
            if ctypes.windll.user32.SystemParametersInfoW(spi_get_client_area_animation, 0, ctypes.byref(enabled), 0) and not enabled.value:
                return 0
        return self.style().styleHint(QStyle.StyleHint.SH_Widget_Animation_Duration)

    def finish_transition(self) -> None:
        self.animation.stop()
        self.setVisible(self.view_action.isChecked())
        self.setMinimumWidth(0)
        self.setMaximumWidth(16777215)
        if not self.isHidden():
            self.parentWidget().resizeDocks([self], [self.expanded_width], Qt.Orientation.Horizontal)


def workstation_settings(secondary_profile: bool = False) -> QSettings:
    if not secondary_profile:
        return QSettings("DesktopFlowWorkshop", APP_NAME)
    # 本机已安装主电脑时，单独保存外部主电脑的配对、项目历史和界面设置。
    folder = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "DesktopFlowWorkshop"
    settings = QSettings(str(folder / "secondary.ini"), QSettings.Format.IniFormat)
    settings.setFallbacksEnabled(False)
    settings.setValue("collaboration/role", "secondary")
    return settings


class MainWindow(QMainWindow):
    def __init__(self, *, secondary_profile: bool = False) -> None:
        super().__init__()
        self.setObjectName("WorkshopWindow")
        self.project = new_project()
        self.project_dir: Path | None = None
        self.current_file: Path | None = None
        self.runner: RunnerThread | None = None
        self.paused = False
        self.pause_reason = ""
        self.scheduled_run = False
        self.run_settings: dict[str, Any] | None = None
        self.estimate: TaskEstimate | None = None
        self._awake_process: QProcess | None = None
        self.breakpoint_active = False
        self.dirty = False
        self.undo_states: list[str] = []
        self.redo_states: list[str] = []
        self._history_current = self._snapshot_project()
        self._history_applying = False
        self.item_by_id: dict[str, QTreeWidgetItem] = {}
        self.recorder = ActionRecorder()
        self.recorder.finished.connect(self.stop_recording)
        self.recording = False
        self.record_target: list[dict[str, Any]] | None = None
        self.last_schedule_key = ""
        self._last_error_screenshot: Path | None = None
        self.pending_projects: list[Path] = []
        self.queue_active = False
        self.coordinator: Coordinator | None = None
        self.secondary_profile = secondary_profile
        self.settings = workstation_settings(secondary_profile)
        if not secondary_profile:
            self._adopt_installed_main_config()
        self.recent_projects = self._load_recent_projects()
        self.autosave = QTimer(self)
        self.autosave.setSingleShot(True)
        self.autosave.timeout.connect(self.save_project_silently)
        self.hotkeys = HotkeyBridge()
        self.hotkeys.toggle_pause.connect(self.toggle_pause)
        self.hotkeys.toggle_run.connect(self.handle_run_shortcut)
        self.schedule_timer = QTimer(self)
        self.schedule_timer.timeout.connect(self.check_schedule)
        self.schedule_timer.timeout.connect(self._refresh_estimate)
        self.schedule_timer.start(1000)
        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
        if APP_ICON_PATH.exists():
            self.setWindowIcon(QIcon(str(APP_ICON_PATH)))
        self.resize(1380, 820)
        self.setMinimumSize(740, 500)
        self._build_ui()
        self._build_menu()
        self._apply_style()
        self._restore_workspace_layout()
        self.rebuild_tree()
        self.update_title()
        self.empty_flow_button.setFocus()

    def _build_ui(self) -> None:
        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        menu_bar = self.menuBar()
        toolbar = QFrame(menu_bar)
        toolbar.setObjectName("TopBar")
        bar = QHBoxLayout(toolbar)
        bar.setContentsMargins(4, 4, 8, 4)
        bar.setSpacing(3)
        brand = QLabel("工坊 · 副电脑" if self.secondary_profile else APP_NAME, menu_bar)
        brand.setObjectName("Brand")
        menu_bar.setCornerWidget(brand, Qt.Corner.TopLeftCorner)
        version_badge = QLabel(f"v{APP_VERSION}")
        version_badge.setObjectName("VersionBadge")
        self.validate_btn = icon_button("验证流程", 0xE73E, "✓", self.validate_flow)
        self.run_btn = QPushButton(command_icon(0xE768, light=True, fallback="▶"), "运行 F9")
        self.run_btn.setToolTip("主窗口激活时按 F9 运行；流程运行中按 F9 停止")
        self.run_btn.setObjectName("RunButton")
        self.run_btn.clicked.connect(self.start_run)
        self.pause_btn = QPushButton()
        self._set_pause_appearance(False)
        self.pause_btn.clicked.connect(self.toggle_pause)
        self.pause_btn.setEnabled(False)
        self.stop_btn = icon_button("停止运行（F9）", 0xE71A, "■", self.stop_run)
        self.stop_btn.setEnabled(False)
        self.record_btn = QPushButton(command_icon(0xE7C8, fallback="●"), "开始录制")
        self.record_btn.clicked.connect(self.toggle_recording)
        for button in (self.run_btn, self.pause_btn, self.stop_btn):
            bar.addWidget(button)
        bar.addSpacing(5)
        bar.addWidget(self.validate_btn)
        bar.addWidget(self.record_btn)
        bar.addSpacing(5)
        menu_bar.setCornerWidget(toolbar, Qt.Corner.TopRightCorner)

        self.workspace = QMainWindow()
        self.workspace.setObjectName("WorkflowWorkspace")
        self.workspace.setWindowFlags(Qt.WindowType.Widget)
        self.workspace.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self.workspace.setDockOptions(QMainWindow.DockOption.AnimatedDocks)
        self.flow_panel = self._build_flow_panel()
        self.workspace.setCentralWidget(self.flow_panel)
        self.toolbox_dock = WorkspaceDock("操作工具箱", "ToolboxDock", 196, self.workspace)
        self.sidebar_tabs = QTabWidget()
        self.sidebar_tabs.setObjectName("SidebarTabs")
        self.sidebar_tabs.setMinimumWidth(184)
        for label, content in (("项目", self._build_project_navigation()), ("步骤库", self._build_toolbox())):
            page = QScrollArea()
            page.setWidgetResizable(True)
            page.setWidget(content)
            self.sidebar_tabs.addTab(page, label)
        self.toolbox_dock.setWidget(self.sidebar_tabs)
        self.workspace.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.toolbox_dock)
        self.inspector = Inspector(lambda: self.project_dir, self.list_collaboration_batches)
        self.inspector.setMinimumWidth(220)
        self.inspector.changed.connect(self.on_inspector_changed)
        self.inspector.capture_requested.connect(self.capture_for_step)
        self.inspector.position_requested.connect(self.pick_mouse_position)
        self.inspector.preview_excel_requested.connect(self.preview_excel)
        self.inspector.preview_template_requested.connect(self.preview_template)
        self.inspector.test_image_requested.connect(self.test_image)
        self.inspector.collaboration_requested.connect(self.open_collaboration)
        self.inspector_dock = WorkspaceDock("当前步骤设置", "InspectorDock", 340, self.workspace)
        self.inspector_dock.setWidget(self.inspector)
        self.workspace.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.inspector_dock)
        left_icon = command_icon(0xE8A0, fallback="▣")
        right_icon = QIcon(left_icon.pixmap(32).transformed(QTransform().scale(-1, 1)))
        for dock, icon in ((self.toolbox_dock, left_icon), (self.inspector_dock, right_icon)):
            toggle = QToolButton()
            dock.view_action.setIcon(icon)
            toggle.setDefaultAction(dock.view_action)
            toggle.setAccessibleName(dock.windowTitle())
            toggle.setToolTip(f"显示或收起{dock.windowTitle()}")
            bar.addWidget(toggle)
        outer.addWidget(self.workspace, 1)

        self.breakpoint_bar = QFrame()
        self.breakpoint_bar.setObjectName("BreakpointBar")
        breakpoint_layout = QHBoxLayout(self.breakpoint_bar)
        breakpoint_layout.setContentsMargins(9, 5, 9, 5)
        self.breakpoint_label = QLabel("◆ 已到达断点")
        self.breakpoint_label.setObjectName("BreakpointLabel")
        continue_button = QPushButton(command_icon(0xE768, light=True, fallback="▶"), "继续运行 F8")
        continue_button.setObjectName("BreakpointContinueButton")
        continue_button.clicked.connect(self.toggle_pause)
        stop_button = QPushButton(command_icon(0xE71A, fallback="■"), "停止 F9")
        stop_button.clicked.connect(self.stop_run)
        breakpoint_layout.addWidget(self.breakpoint_label, 1)
        breakpoint_layout.addWidget(continue_button)
        breakpoint_layout.addWidget(stop_button)
        self.breakpoint_bar.hide()
        outer.addWidget(self.breakpoint_bar)

        status = QFrame()
        status.setObjectName("StatusBar")
        status.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.status_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, status)
        self.status_layout.setContentsMargins(9, 4, 9, 4)
        self.status_layout.setSpacing(4)
        status_info = QHBoxLayout()
        self.status_layout.addLayout(status_info)
        self.status_label = QLabel("就绪")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.metrics_label = QLabel("错误 0｜跳过 0")
        self.error_screenshot_btn = QPushButton(command_icon(0xE8B7, fallback="→"), "定位报错截图")
        self.error_screenshot_btn.clicked.connect(self.open_error_screenshot)
        self.error_screenshot_btn.hide()
        status_info.addWidget(self.status_label, 1)
        status_info.addWidget(self.error_screenshot_btn)
        status_info.addWidget(self.metrics_label)
        status_info.addWidget(version_badge)
        status_info.addStretch()
        status_layout = QHBoxLayout()
        self.status_layout.addLayout(status_layout)
        status_layout.addStretch()
        self.elapsed_label = QLabel()
        self.elapsed_label.setToolTip("从第一步开始累计，不含倒计时和暂停时间")
        self.remaining_label = QLabel()
        self.remaining_label.setToolTip("按当前进度估算还需执行的时长，不含暂停和非运行时段")
        self.estimate_label = QLabel()
        self.estimate_label.setAccessibleName("预计完成时间")
        for label in (self.elapsed_label, self.remaining_label, self.estimate_label):
            label.setContentsMargins(8, 0, 0, 0)
            status_layout.addWidget(label)
        self.progress_count = QLabel()
        self.progress_count.setContentsMargins(10, 0, 0, 0)
        self.task_progress = QProgressBar()
        self.task_progress.setObjectName("TaskProgress")
        self.task_progress.setAccessibleName("当前任务进度")
        self.task_progress.setTextVisible(False)
        self.task_progress.setFixedHeight(6)
        self.task_progress.setMinimumWidth(60)
        self.task_progress.setMaximumWidth(112)
        self.progress_percent = QLabel()
        self.progress_percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.progress_percent.setFixedWidth(self.progress_percent.fontMetrics().horizontalAdvance("100%") + 4)
        status_layout.addWidget(self.progress_count)
        status_layout.addWidget(self.task_progress)
        status_layout.addWidget(self.progress_percent)
        self._set_task_progress()
        outer.addWidget(status)
        self.setCentralWidget(central)

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        if hasattr(self, "status_layout"):
            compact = event.size().width() < 980
            self.status_layout.setDirection(
                QBoxLayout.Direction.TopToBottom if compact else QBoxLayout.Direction.LeftToRight
            )
            self.status_layout.setStretch(0, 0 if compact else 1)
            self.status_layout.itemAt(0).layout().setStretch(4, 1 if compact else 0)

    def _build_project_navigation(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("SidePanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(7, 7, 7, 7)
        layout.setSpacing(3)
        for title, glyph, slot in (
            ("新建项目", 0xE710, self.new_project),
            ("打开项目", 0xE8B7, self.open_project),
            ("历史项目", 0xE81C, self.show_recent_projects),
        ):
            button = QPushButton(command_icon(glyph), title)
            button.setObjectName("SidebarLink")
            button.clicked.connect(slot)
            layout.addWidget(button)
        recent_title = QLabel("最近项目")
        recent_title.setObjectName("SidebarSection")
        layout.addWidget(recent_title)
        self.sidebar_recent = QListWidget()
        self.sidebar_recent.setObjectName("SidebarRecent")
        self.sidebar_recent.setAccessibleName("最近项目")
        self.sidebar_recent.setIconSize(self.run_btn.iconSize())
        self.sidebar_recent.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.sidebar_recent.setToolTip("双击或按 Enter 打开项目")
        self.sidebar_recent.itemActivated.connect(self._open_sidebar_project)
        layout.addWidget(self.sidebar_recent)
        self.sidebar_recent_hint = QLabel("打开过的项目会显示在这里")
        self.sidebar_recent_hint.setWordWrap(True)
        self.sidebar_recent_hint.setObjectName("WorkspaceDetails")
        layout.addWidget(self.sidebar_recent_hint)
        self.refresh_sidebar_projects()
        layout.addStretch()
        project_tools = QLabel("工作区工具")
        project_tools.setObjectName("SidebarSection")
        layout.addWidget(project_tools)
        self.global_region_btn = QPushButton(command_icon(0xE7A8), "")
        self.global_region_btn.clicked.connect(self.set_global_screen_region)
        self.refresh_global_region_button()
        for title, glyph, slot in (
            ("项目设置", 0xE713, self.edit_settings),
            ("打开运行记录", 0xE8B7, self.open_runs),
            ("局域网协同", 0xE774, self.open_collaboration),
            ("多流程安全队列", 0xE7BC, self.open_project_queue),
        ):
            button = QPushButton(command_icon(glyph), title)
            button.setObjectName("SidebarLink")
            button.clicked.connect(slot)
            layout.addWidget(button)
        self.global_region_btn.setObjectName("SidebarLink")
        layout.addWidget(self.global_region_btn)
        return panel

    def refresh_sidebar_projects(self) -> None:
        self.sidebar_recent.clear()
        for record in self.recent_projects[:4]:
            item = QListWidgetItem(command_icon(0xE7C3, fallback="›"), record["name"])
            item.setToolTip(record["path"])
            item.setData(Qt.ItemDataRole.UserRole, record["path"])
            self.sidebar_recent.addItem(item)
        count = self.sidebar_recent.count()
        self.sidebar_recent.setFixedHeight(count * 26 + 2)
        self.sidebar_recent.setVisible(bool(count))
        self.sidebar_recent_hint.setVisible(not count)

    def _open_sidebar_project(self, item: QListWidgetItem) -> None:
        if self.runner:
            self.status_label.setText("流程仍在运行，停止后可切换项目")
            return
        directory = Path(item.data(Qt.ItemDataRole.UserRole))
        if self._confirm_discard():
            self._open_project_directory(directory)

    def _show_step_library(self) -> None:
        self.sidebar_tabs.setCurrentIndex(1)
        self.toolbox_dock.set_panel_visible(True)
        self.sidebar_tabs.tabBar().setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _build_toolbox(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("SidePanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(6, 5, 6, 5)
        layout.setSpacing(2)
        for key in ["launch_app", "click", "text", "hotkey", "wait", "screenshot", "image_check", "image_wait", "loop", "excel_write", "ocr", "breakpoint"]:
            if key in ("screenshot", "loop", "breakpoint"):
                layout.addSpacing(6)
            button = QPushButton(command_icon(STEP_ICONS[key]), STEP_TYPES[key])
            button.setObjectName("BreakpointToolboxButton" if key == "breakpoint" else "ToolboxButton")
            button.clicked.connect(lambda _checked=False, step_type=key: self.add_step(step_type))
            layout.addWidget(button)
        layout.addStretch()
        return panel

    def _build_flow_panel(self) -> QWidget:
        panel = QFrame()
        panel.setMinimumWidth(280)
        panel.setObjectName("FlowPanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 12, 12, 6)
        layout.setSpacing(6)
        self.workspace_title = ElidingLabel()
        self.workspace_title.setObjectName("WorkspaceHeading")
        self.workspace_details = QLabel()
        self.workspace_details.setObjectName("WorkspaceDetails")
        heading = QHBoxLayout()
        heading.addWidget(self.workspace_title, 1)
        heading.addWidget(self.workspace_details)
        layout.addLayout(heading)
        header = QHBoxLayout()
        header.setSpacing(1)
        add = QToolButton()
        add.setIcon(command_icon(0xE710))
        add.setToolTip("添加步骤")
        add.setAccessibleName("添加步骤")
        add.setObjectName("CommandIcon")
        add.setFixedWidth(28)
        add.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(add)
        for key, name in STEP_TYPES.items():
            if key == "note":
                continue
            action = menu.addAction(command_icon(STEP_ICONS[key]), name)
            action.triggered.connect(lambda _checked=False, step_type=key: self.add_step(step_type))
        add.setMenu(menu)
        header.addWidget(add)
        for label, glyph, fallback, slot in (
            ("复制", 0xE8C8, "▣", self.duplicate_step),
            ("删除所选", 0xE74D, "×", self.delete_step),
            ("撤销", 0xE7A7, "↶", self.undo),
            ("重做", 0xE7A6, "↷", self.redo),
            ("上移", 0xE74A, "↑", lambda: self.move_step(-1)),
            ("下移", 0xE74B, "↓", lambda: self.move_step(1)),
            ("测试此步骤", 0xE721, "?", self.test_selected_step),
            ("从此处运行", 0xE768, "▶", self.run_from_selected),
        ):
            if label in ("撤销", "上移", "测试此步骤"):
                header.addSpacing(4)
            header.addWidget(icon_button(label, glyph, fallback, slot))
        header.addStretch()
        layout.addLayout(header)
        drag_help = QLabel("拖动调整顺序或层级  ·  Ctrl / Shift 多选")
        drag_help.setToolTip("上下拖动调整顺序，向右进入下一层，向左返回上一层。按 Ctrl 或 Shift 多选。")
        drag_help.setObjectName("DragHelp")
        drag_help.setWordWrap(True)
        self.tree = WorkflowTree()
        self.tree.setObjectName("FlowTree")
        self.tree.setAccessibleName("流程步骤")
        self.tree.setAccessibleDescription(drag_help.toolTip())
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels(["步骤名称", "最近状态"])
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.setAlternatingRowColors(False)
        self.tree.setIndentation(17)
        self.tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.currentItemChanged.connect(self.on_selection_changed)
        self.tree.move_requested.connect(self.move_step_by_drag)
        self.empty_flow_hint = QFrame()
        self.empty_flow_hint.setObjectName("FlowEmptyHint")
        empty = QVBoxLayout(self.empty_flow_hint)
        empty.setContentsMargins(10, 12, 10, 12)
        empty.setSpacing(5)
        empty.addStretch()
        empty_title = QLabel("添加第一个步骤")
        empty_title.setObjectName("InspectorHeading")
        empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_flow_button = QPushButton(command_icon(0xE710), "打开步骤库")
        self.empty_flow_button.clicked.connect(self._show_step_library)
        empty.addWidget(empty_title)
        empty.addWidget(self.empty_flow_button, alignment=Qt.AlignmentFlag.AlignHCenter)
        empty.addStretch()
        layout.addWidget(self.empty_flow_hint, 1)
        layout.addWidget(self.tree, 1)
        layout.addWidget(drag_help)
        self.drag_help = drag_help
        return panel

    def _build_menu(self) -> None:
        file_menu = self.menuBar().addMenu("文件")
        actions = [
            ("新建项目", "Ctrl+N", self.new_project),
            ("打开项目", "Ctrl+O", self.open_project),
            ("历史项目", "Ctrl+Shift+O", self.show_recent_projects),
        ]
        for text, shortcut, slot in actions:
            action = QAction(text, self)
            action.setShortcut(QKeySequence(shortcut))
            action.triggered.connect(slot)
            file_menu.addAction(action)
        file_menu.addSeparator()
        quit_action = QAction("退出", self)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)
        edit_menu = self.menuBar().addMenu("编辑")
        undo_action = QAction("撤销", self)
        undo_action.setShortcut(QKeySequence("Ctrl+Z"))
        undo_action.triggered.connect(self.undo)
        redo_action = QAction("重做", self)
        redo_action.setShortcuts([QKeySequence("Ctrl+Y"), QKeySequence("Ctrl+Shift+Z")])
        redo_action.triggered.connect(self.redo)
        edit_menu.addActions([undo_action, redo_action])
        view_menu = self.menuBar().addMenu("视图")
        view_menu.addActions([self.toolbox_dock.view_action, self.inspector_dock.view_action])
        view_menu.addSeparator()
        view_menu.addAction("恢复默认布局", self._reset_workspace_layout)
        QShortcut(QKeySequence("Delete"), self.tree, activated=self.delete_step)

    def _reset_workspace_layout(self) -> None:
        for dock, area, width in (
            (self.toolbox_dock, Qt.DockWidgetArea.LeftDockWidgetArea, 196),
            (self.inspector_dock, Qt.DockWidgetArea.RightDockWidgetArea, 340),
        ):
            dock.expanded_width = width
            dock.view_action.setChecked(True)
            self.workspace.addDockWidget(area, dock)
            dock.finish_transition()
        self.workspace.resizeDocks([self.toolbox_dock, self.inspector_dock], [196, 340], Qt.Orientation.Horizontal)

    def _restore_workspace_layout(self) -> None:
        self._reset_workspace_layout()
        geometry = self.settings.value("workspace/v1/geometry")
        if isinstance(geometry, QByteArray):
            self.restoreGeometry(geometry)
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        state = self.settings.value("workspace/v1/docks")
        if isinstance(state, QByteArray) and self.workspace.restoreState(state):
            for dock in (self.toolbox_dock, self.inspector_dock):
                dock.view_action.setChecked(not dock.isHidden())
                width = self.settings.value(f"workspace/v1/{dock.objectName()}", dock.expanded_width, type=int)
                if width > 0:
                    dock.expanded_width = width

    def _save_workspace_layout(self) -> None:
        for dock in (self.toolbox_dock, self.inspector_dock):
            if dock.animation.state() == QVariantAnimation.State.Running:
                dock.finish_transition()
            width = dock.expanded_width if dock.isHidden() else dock.width()
            self.settings.setValue(f"workspace/v1/{dock.objectName()}", width)
        self.settings.setValue("workspace/v1/geometry", self.saveGeometry())
        self.settings.setValue("workspace/v1/docks", self.workspace.saveState())
        self.settings.sync()

    def _apply_style(self) -> None:
        self.setStyleSheet(
            """
            QWidget { color: #2B2B2B; font-family: "Microsoft YaHei UI"; font-size: 12px; }
            QMainWindow#WorkshopWindow, QDialog { background: #F6F6F5; }
            #WorkflowWorkspace { background: transparent; }
            QMenuBar { background: rgba(255, 255, 255, 220); border-bottom: 1px solid #E1E1DF; }
            QMenuBar::item { background: transparent; padding: 10px 9px; }
            QMenu { background: #FFFFFF; border: 1px solid #D2D2D2; padding: 4px; }
            QMenu::item { padding: 4px 24px; }
            QMenu::separator { height: 1px; background: #E5E5E5; margin: 4px 6px; }
            QMenuBar::item:selected, QMenu::item:selected { background: #EEEEEE; color: #3A3A3A; }
            #TopBar { background: transparent; }
            #Brand { padding: 0 14px; font-size: 14px; font-weight: 700; color: #242424; }
            #VersionBadge { color: #636363; padding-left: 8px; font-family: Consolas, "Microsoft YaHei UI"; font-size: 11px; }
            #SidePanel, #SidebarTabs { background: #F3F3F2; }
            #FlowPanel { background: #FFFFFF; }
            QMainWindow::separator { background: #E8E8E6; width: 4px; height: 4px; }
            QMainWindow::separator:hover { background: #A6A6A6; }
            QDockWidget { color: #252525; font-weight: 600; }
            QDockWidget::title { background: #F6F6F5; text-align: left; padding: 6px 10px; }
            QDockWidget::close-button { width: 20px; height: 20px; margin-right: 5px; border: 1px solid transparent; border-radius: 4px; }
            QDockWidget::close-button:hover { background: #ECECEC; border-color: #C8C8C8; }
            #WorkspaceHeading { font-size: 21px; font-weight: 600; color: #202020; }
            #WorkspaceDetails { font-size: 11px; color: #585858; }
            #InspectorContext, #InspectorForm { background: #FAFAF9; }
            #InspectorHeading { font-size: 14px; font-weight: 700; color: #292929; }
            #SidebarTabs::pane { border: 0; border-top: 1px solid #DADADA; }
            #SidebarTabs QTabBar::tab { background: transparent; padding: 5px 10px; color: #555555; border-bottom: 2px solid transparent; }
            #SidebarTabs QTabBar::tab:selected { color: #1D1D1D; border-bottom: 2px solid #4A4A4A; }
            #SidebarTabs QTabBar::tab:focus { background: #E3E3E3; }
            #SidebarSection { padding: 9px 6px 2px; font-size: 11px; color: #646462; font-weight: 600; }
            #SidebarLink { text-align: left; background: transparent; border: 1px solid transparent; padding: 3px 6px; }
            #SidebarLink:hover, #SidebarLink:focus { background: #E4E4E4; border-color: #CECECE; }
            #SidebarRecent { background: transparent; border: 1px solid transparent; }
            #SidebarRecent::item { height: 25px; padding: 0 4px; border-radius: 4px; }
            #SidebarRecent::item:selected, #SidebarRecent::item:hover { background: #DDDDDD; color: #222222; }
            #SectionLabel { font-weight: 600; color: #51514F; min-height: 18px; padding-top: 5px; border-top: 1px solid #E3E3E1; }
            #EmptyHint { color: #656563; padding: 3px 0; }
            #FlowEmptyHint { background: transparent; }
            #DragHelp { color: #696967; font-size: 11px; padding-top: 2px; }
            #RecentTitle { font-size: 22px; font-weight: 700; color: #202020; padding: 4px 0 0 0; }
            #RecentHint { color: #6E6E6E; padding: 0 0 8px 0; }
            #RecentProjectList { background: #FFFFFF; border: 1px solid #E2E2E2; border-radius: 8px; outline: 0; }
            #RecentProjectList::item { min-height: 43px; padding: 5px 8px; border-bottom: 1px solid #F1F1F1; }
            #RecentProjectList::item:selected { background: #E7E7E7; color: #202020; }
            #CollaborationButton { background: #F1F1F1; border-color: #B0B0B0; color: #494949; font-weight: 700; }
            #CollaborationTitle { font-size: 22px; font-weight: 700; color: #202020; }
            #CollaborationSubtitle { color: #6E6E6E; padding-bottom: 5px; }
            #NodeBar { background: #212121; border-radius: 8px; }
            #NodeStatus { background: transparent; color: #C7C7C7; font-weight: 700; }
            #TaskStatus { background: transparent; color: #E4E4E4; font-family: Consolas, "Microsoft YaHei UI"; }
            #PairingCode { background: #F3F3F3; color: #4C4C4C; border: 1px solid #C6C6C6; border-radius: 6px; padding: 10px; font-size: 16px; font-weight: 700; }
            #CollaborationMessage { color: #626262; background: #F3F3F3; border-radius: 6px; padding: 8px; }
            #ServerList { background: #FFFFFF; border: 1px solid #E2E2E2; border-radius: 7px; outline: 0; }
            #ServerList::item { min-height: 40px; padding: 8px 10px; border-bottom: 1px solid #F1F1F1; }
            #ServerList::item:selected { background: #E7E7E7; color: #202020; }
            QPushButton, QToolButton { background: #FFFFFF; border: 1px solid #D5D5D5; border-radius: 5px; min-height: 18px; padding: 3px 7px; }
            QPushButton:hover, QToolButton:hover { border-color: #929292; color: #404040; background: #F5F5F5; }
            QPushButton:pressed, QToolButton:pressed { background: #E7E7E7; border-color: #8D8D8D; }
            QPushButton:focus, QToolButton:focus { border-color: #525252; }
            QToolButton:checked { background: #DEDEDE; border-color: #C2C2C2; }
            QPushButton:disabled { color: #AEAEAE; background: #F5F5F5; }
            #RunButton { background: #232323; color: #FFFFFF; border-color: #232323; font-weight: 700; }
            #RunButton:hover, #RunButton:pressed { background: #3C3C3C; }
            #RunButton:focus { border-color: #2B2B2B; }
            #RunButton:disabled { color: #737373; background: #EAEAEA; border-color: #D6D6D6; }
            #CoordinateButton { background: #EFEFEF; border: 2px solid #565656; color: #222222; font-weight: 700; padding: 4px; }
            #CoordinateButton:hover { background: #DFDFDF; border-color: #333333; }
            #BreakpointHint { color: #4C4C4C; background: #F3F3F3; border: 1px solid #C6C6C6; border-radius: 6px; padding: 10px; }
            #BreakpointBar { background: #F3F3F3; border-top: 1px solid #C6C6C6; border-bottom: 1px solid #C6C6C6; }
            #BreakpointLabel { background: transparent; color: #4C4C4C; font-weight: 700; }
            #BreakpointContinueButton { background: #848484; color: #FFFFFF; border-color: #626262; font-weight: 700; }
            #BreakpointContinueButton:hover { background: #626262; color: #FFFFFF; }
            #CommandIcon, #TopBar QPushButton, #TopBar QToolButton { background: transparent; border: 1px solid transparent; }
            #CommandIcon { padding: 2px; min-height: 20px; }
            #CommandIcon:hover, #TopBar QPushButton:hover, #TopBar QToolButton:hover { background: #EDEDEB; }
            #CommandIcon:pressed, #TopBar QToolButton:checked { background: #E3E3E1; }
            #CommandIcon:focus, #TopBar QPushButton:focus, #TopBar QToolButton:focus { border-color: #5A5A58; }
            #TopBar #RunButton { background: #242424; color: white; padding: 3px 10px; }
            #TopBar #RunButton:hover { background: #414141; }
            #TopBar #RunButton:disabled { background: #E6E6E4; color: #747472; }
            #TopBar #RunButton:focus { border-color: #A6A6A4; }
            #ToolboxButton { text-align: left; border: 1px solid transparent; padding: 3px 6px; background: transparent; }
            #ToolboxButton:hover { background: rgba(40, 40, 40, 20); }
            #ToolboxButton:focus { border-color: #777777; }
            #BreakpointToolboxButton { text-align: left; border: 1px solid #C6C6C6; padding: 3px 6px; background: #F9F9F9; color: #505050; font-weight: 700; }
            #BreakpointToolboxButton:hover { background: #F0F0F0; border-color: #848484; color: #464646; }
            QTreeWidget, QTableWidget, QListWidget { background: #FFFFFF; border: 1px solid #DBDBDB; border-radius: 5px; alternate-background-color: #F8F8F8; }
            QTreeWidget:focus, QTableWidget:focus, QListWidget:focus { border-color: #8D8D8D; }
            QTreeWidget::item { min-height: 23px; border-bottom: 1px solid #F1F1F1; }
            QTreeWidget::item:selected { background: #E7E7E7; color: #202020; }
            QHeaderView::section { background: #F4F4F4; border: 0; border-bottom: 1px solid #E2E2E2; padding: 4px 6px; color: #6F6F6F; }
            #FlowTree { border: 0; border-top: 1px solid #E1E1DF; border-radius: 0; }
            #FlowTree:focus { border-top-color: #777775; }
            #FlowTree QHeaderView::section { background: white; color: #646462; padding: 5px 4px; }
            #FlowTree::item { min-height: 27px; border: 0; }
            #FlowTree::item:hover { background: #F4F4F2; }
            #FlowTree::item:selected { background: #E4E4E2; color: #171717; }
            QLineEdit, QTextEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTimeEdit { background: #FFFFFF; border: 1px solid #D3D3D3; border-radius: 4px; min-height: 18px; padding: 3px 5px; selection-background-color: #545454; }
            QLineEdit:focus, QTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QTimeEdit:focus { border-color: #606060; }
            QCheckBox { accent-color: #ABABAB; }
            QRadioButton { accent-color: #484848; }
            QComboBox { padding-right: 31px; }
            QComboBox::drop-down { subcontrol-origin: border; subcontrol-position: top right; width: 27px; background: #F9F9F9; border-left: 1px solid #DDDDDD; border-top-right-radius: 4px; border-bottom-right-radius: 4px; }
            QComboBox::drop-down:hover { background: #EFEFEF; }
            QComboBox::drop-down:pressed, QComboBox::drop-down:on { background: #E4E4E4; }
            QComboBox::down-arrow { image: url("@ASSETS@/spin_down.svg"); width: 10px; height: 10px; }
            QSpinBox, QDoubleSpinBox, QTimeEdit { padding-right: 31px; }
            QSpinBox::up-button, QDoubleSpinBox::up-button, QTimeEdit::up-button { subcontrol-origin: border; subcontrol-position: top right; width: 27px; background: #F9F9F9; border-left: 1px solid #DDDDDD; border-bottom: 1px solid #E8E8E8; border-top-right-radius: 4px; }
            QSpinBox::down-button, QDoubleSpinBox::down-button, QTimeEdit::down-button { subcontrol-origin: border; subcontrol-position: bottom right; width: 27px; background: #F9F9F9; border-left: 1px solid #DDDDDD; border-bottom-right-radius: 4px; }
            QSpinBox::up-button:hover, QSpinBox::down-button:hover, QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover, QTimeEdit::up-button:hover, QTimeEdit::down-button:hover { background: #EFEFEF; }
            QSpinBox::up-button:pressed, QSpinBox::down-button:pressed, QDoubleSpinBox::up-button:pressed, QDoubleSpinBox::down-button:pressed, QTimeEdit::up-button:pressed, QTimeEdit::down-button:pressed { background: #E4E4E4; }
            QSpinBox::up-arrow, QDoubleSpinBox::up-arrow, QTimeEdit::up-arrow { image: url("@ASSETS@/spin_up.svg"); width: 10px; height: 10px; }
            QSpinBox::down-arrow, QDoubleSpinBox::down-arrow, QTimeEdit::down-arrow { image: url("@ASSETS@/spin_down.svg"); width: 10px; height: 10px; }
            QScrollArea { border: 0; background: transparent; }
            QScrollArea > QWidget { background: transparent; }
            QScrollBar:vertical { background: rgba(128, 128, 128, 24); width: 9px; margin: 1px; border-radius: 6px; }
            QScrollBar::handle:vertical { background: rgba(93, 93, 93, 150); min-height: 34px; border-radius: 5px; }
            QScrollBar::handle:vertical:hover { background: rgba(54, 54, 54, 218); }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; background: transparent; }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
            QScrollBar:horizontal { background: rgba(128, 128, 128, 24); height: 9px; margin: 1px; border-radius: 6px; }
            QScrollBar::handle:horizontal { background: rgba(93, 93, 93, 150); min-width: 34px; border-radius: 5px; }
            QScrollBar::handle:horizontal:hover { background: rgba(54, 54, 54, 218); }
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; background: transparent; }
            QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; }
            #StatusBar { background: #FAFAF9; border-top: 1px solid #DDDDDB; }
            #StatusBar QLabel { background: transparent; color: #464644; }
            QProgressBar#TaskProgress { border: none; border-radius: 3px; background: #E1E1DF; }
            QProgressBar#TaskProgress::chunk { border-radius: 3px; background: #343432; }
            """.replace("@ASSETS@", APP_ICON_PATH.parent.as_posix())
        )

    def update_title(self) -> None:
        marker = " *" if self.dirty else ""
        title = str(self.project.get("name", "未命名流程"))
        role = "（副电脑）" if self.secondary_profile else ""
        self.setWindowTitle(f"{title}{marker} — {APP_NAME}{role} v{APP_VERSION}")
        self.workspace_title.setText(title)
        self.workspace_title.setToolTip(f"{title}\n{self.project_dir or '未保存项目'}")

    def _snapshot_project(self) -> str:
        return json.dumps(self.project, ensure_ascii=False, sort_keys=True, default=str)

    def _reset_history(self) -> None:
        self.undo_states.clear()
        self.redo_states.clear()
        self._history_current = self._snapshot_project()

    def _record_history(self) -> None:
        if self._history_applying:
            return
        current = self._snapshot_project()
        if current != self._history_current:
            self.undo_states.append(self._history_current)
            self.undo_states = self.undo_states[-100:]
            self.redo_states.clear()
            self._history_current = current

    def undo(self) -> None:
        if self.runner or not self.undo_states:
            return
        current_id = self.tree.currentItem().data(0, STEP_ROLE) if self.tree.currentItem() else None
        self.redo_states.append(self._snapshot_project())
        state = self.undo_states.pop()
        self._history_applying = True
        self.project = json.loads(state)
        self._history_current = state
        self._history_applying = False
        self.dirty = True
        self.rebuild_tree(str(current_id) if current_id else None)
        self.update_title()
        if self.project_dir:
            self.autosave.start(500)

    def redo(self) -> None:
        if self.runner or not self.redo_states:
            return
        current_id = self.tree.currentItem().data(0, STEP_ROLE) if self.tree.currentItem() else None
        self.undo_states.append(self._snapshot_project())
        state = self.redo_states.pop()
        self._history_applying = True
        self.project = json.loads(state)
        self._history_current = state
        self._history_applying = False
        self.dirty = True
        self.rebuild_tree(str(current_id) if current_id else None)
        self.update_title()
        if self.project_dir:
            self.autosave.start(500)

    def mark_dirty(self) -> None:
        self._record_history()
        self.dirty = True
        self.update_title()
        if self.project_dir:
            self.autosave.start(500)

    def rebuild_tree(self, select_id: str | None = None) -> None:
        self.tree.blockSignals(True)
        self.tree.clear()
        self.item_by_id.clear()
        self._append_steps(None, self.project.get("steps", []))
        self.tree.expandAll()
        self.tree.blockSignals(False)
        has_steps = self.tree.topLevelItemCount() > 0
        self.empty_flow_hint.setVisible(not has_steps)
        self.tree.setVisible(has_steps)
        self.drag_help.setVisible(has_steps)
        self.workspace_details.setText(f"{len(self.item_by_id)} 个步骤")
        if select_id and select_id in self.item_by_id:
            self.tree.setCurrentItem(self.item_by_id[select_id])
        elif not self.tree.currentItem():
            self.inspector.set_step(None)
        if hasattr(self, "global_region_btn"):
            self.refresh_global_region_button()

    def _append_steps(self, parent: QTreeWidgetItem | None, steps: list[dict[str, Any]]) -> None:
        for step in steps:
            item = QTreeWidgetItem([step.get("name", STEP_TYPES.get(step.get("type"), "未知步骤")), ""])
            item.setData(0, STEP_ROLE, step["id"])
            item.setData(0, TYPE_ROLE, step.get("type"))
            step_type = step.get("type")
            item.setToolTip(0, f"{item.text(0)} · {STEP_TYPES.get(step_type, '未知步骤')}")
            if step_type in STEP_ICONS:
                item.setIcon(0, command_icon(STEP_ICONS[step_type]))
            if not step.get("enabled", True):
                item.setForeground(0, QColor("#707070"))
                item.setText(1, "○ 已禁用")
            if parent:
                parent.addChild(item)
            else:
                self.tree.addTopLevelItem(item)
            self.item_by_id[step["id"]] = item
            if step.get("type") == "loop":
                self._append_steps(item, step.get("children", []))
            elif step.get("type") == "image_check":
                found = QTreeWidgetItem(["找到图片", "分支"])
                found.setData(0, BRANCH_ROLE, (step["id"], "found_steps"))
                found.setForeground(0, QColor("#404040"))
                missing = QTreeWidgetItem(["未找到图片", "分支"])
                missing.setData(0, BRANCH_ROLE, (step["id"], "missing_steps"))
                missing.setForeground(0, QColor("#666666"))
                item.addChildren([found, missing])
                self._append_steps(found, step.get("found_steps", []))
                self._append_steps(missing, step.get("missing_steps", []))

    def on_selection_changed(self, current: QTreeWidgetItem | None, _previous: QTreeWidgetItem | None) -> None:
        step = self._step_for_item(current)
        self.inspector.set_step(step)

    def on_inspector_changed(self) -> None:
        item = self.tree.currentItem()
        step = self._step_for_item(item)
        if step:
            item.setText(0, step.get("name", STEP_TYPES[step["type"]]))
            item.setText(1, "" if step.get("enabled", True) else "○ 已禁用")
            self.inspector.refresh_context()
        self.mark_dirty()

    def _find_step_list(self, target_id: str, steps: list[dict[str, Any]] | None = None) -> tuple[list[dict[str, Any]], int] | None:
        steps = self.project.get("steps", []) if steps is None else steps
        for index, step in enumerate(steps):
            if step.get("id") == target_id:
                return steps, index
            child_lists = []
            if step.get("type") == "loop":
                child_lists.append(step.get("children", []))
            elif step.get("type") == "image_check":
                child_lists.extend([step.get("found_steps", []), step.get("missing_steps", [])])
            for child_list in child_lists:
                found = self._find_step_list(target_id, child_list)
                if found:
                    return found
        return None

    def _find_step(self, step_id: str) -> dict[str, Any] | None:
        return next((step for step in iter_steps(self.project.get("steps", [])) if step.get("id") == step_id), None)

    def _owner_for_list(
        self, target: list[dict[str, Any]], steps: list[dict[str, Any]] | None = None
    ) -> tuple[dict[str, Any] | None, str | None]:
        steps = self.project.get("steps", []) if steps is None else steps
        if steps is target:
            return None, None
        for step in steps:
            child_lists: list[tuple[str, list[dict[str, Any]]]] = []
            if step.get("type") == "loop":
                child_lists.append(("children", step.get("children", [])))
            elif step.get("type") == "image_check":
                child_lists.extend(
                    [
                        ("found_steps", step.get("found_steps", [])),
                        ("missing_steps", step.get("missing_steps", [])),
                    ]
                )
            for key, children in child_lists:
                if children is target:
                    return step, key
                owner, owner_key = self._owner_for_list(target, children)
                if owner:
                    return owner, owner_key
        return None, None

    def move_step_by_drag(self, source_id: str, spec: dict[str, Any]) -> None:
        if self.runner or self.recording:
            return
        source_info = self._find_step_list(source_id)
        if not source_info:
            return
        source_list, source_index = source_info
        source_step = source_list[source_index]
        descendant_ids = {str(step.get("id")) for step in iter_steps([source_step])}
        destination_id = str(spec.get("target_id") or spec.get("parent_id") or "")
        if destination_id in descendant_ids:
            self.status_label.setText("不能把步骤拖入自身或自己的子步骤")
            self.rebuild_tree(source_id)
            return
        owner, _owner_key = self._owner_for_list(source_list)
        if spec.get("kind") == "outdent" and owner is None:
            self.status_label.setText("当前步骤已经位于最上层")
            self.rebuild_tree(source_id)
            return

        source_list.pop(source_index)
        try:
            kind = spec["kind"]
            if kind == "root_end":
                destination = self.project.setdefault("steps", [])
                destination_index = len(destination)
            elif kind == "into_loop":
                target = self._find_step(str(spec["target_id"]))
                if not target or target.get("type") != "loop":
                    raise ValueError("目标循环不存在")
                destination = target.setdefault("children", [])
                destination_index = len(destination)
            elif kind == "into_branch":
                target = self._find_step(str(spec["parent_id"]))
                branch_key = str(spec["branch_key"])
                if not target or target.get("type") != "image_check" or branch_key not in {"found_steps", "missing_steps"}:
                    raise ValueError("目标判断分支不存在")
                destination = target.setdefault(branch_key, [])
                destination_index = len(destination)
            elif kind == "outdent":
                owner_info = self._find_step_list(str(owner["id"]))
                if not owner_info:
                    raise ValueError("无法找到上一层级")
                destination, owner_index = owner_info
                destination_index = owner_index + 1
            elif kind in {"before", "after"}:
                target_info = self._find_step_list(str(spec["target_id"]))
                if not target_info:
                    raise ValueError("目标步骤不存在")
                destination, target_index = target_info
                destination_index = target_index + (1 if kind == "after" else 0)
            else:
                raise ValueError("未知拖拽操作")
            destination.insert(destination_index, source_step)
        except Exception as exc:
            source_list.insert(min(source_index, len(source_list)), source_step)
            self.status_label.setText(f"拖拽失败：{exc}")
            self.rebuild_tree(source_id)
            return

        self.mark_dirty()
        self.rebuild_tree(source_id)
        hint, _style = WorkflowTree._hint_for_spec(spec)
        self.status_label.setText(hint.replace("松开后", "已"))

    def _step_for_item(self, item: QTreeWidgetItem | None) -> dict[str, Any] | None:
        if not item:
            return None
        step_id = item.data(0, STEP_ROLE)
        return self._find_step(str(step_id)) if step_id else None

    def _insertion_target(self) -> tuple[list[dict[str, Any]], int]:
        current = self.tree.currentItem()
        if not current:
            steps = self.project.setdefault("steps", [])
            return steps, len(steps)
        branch = current.data(0, BRANCH_ROLE)
        if branch:
            parent = self._find_step(branch[0])
            target = parent[branch[1]]
            return target, len(target)
        step = self._step_for_item(current)
        if not step:
            steps = self.project.setdefault("steps", [])
            return steps, len(steps)
        if step.get("type") == "loop":
            target = step.setdefault("children", [])
            return target, len(target)
        found = self._find_step_list(step["id"])
        return (found[0], found[1] + 1) if found else (self.project["steps"], len(self.project["steps"]))

    def add_step(self, step_type: str) -> None:
        if self.runner:
            return
        target, index = self._insertion_target()
        if step_type == "excel_write" and not self._list_inside_loop(target):
            QMessageBox.information(self, "需要 Excel 循环", "请先选中 Excel 循环或循环内的步骤，再添加 Excel 写入。")
            return
        step = default_step(step_type)
        target.insert(index, step)
        self.mark_dirty()
        self.rebuild_tree(step["id"])

    def _list_inside_loop(self, target: list[dict[str, Any]]) -> bool:
        def visit(steps: list[dict[str, Any]], inside_loop: bool) -> bool:
            if steps is target:
                return inside_loop
            for step in steps:
                if step.get("type") == "loop" and visit(step.get("children", []), True):
                    return True
                if step.get("type") == "image_check":
                    if visit(step.get("found_steps", []), inside_loop):
                        return True
                    if visit(step.get("missing_steps", []), inside_loop):
                        return True
            return False

        return visit(self.project.get("steps", []), False)

    def delete_step(self) -> None:
        if self.runner:
            return
        items = [item for item in self.tree.selectedItems() if item.data(0, STEP_ROLE)]
        selected_ids = {str(item.data(0, STEP_ROLE)) for item in items}
        items = [
            item
            for item in items
            if not any(
                str(parent.data(0, STEP_ROLE) or "") in selected_ids
                for parent in self._item_parents(item)
            )
        ]
        removed = 0
        for item in items:
            found = self._find_step_list(str(item.data(0, STEP_ROLE)))
            if found:
                found[0].pop(found[1])
                removed += 1
        if removed:
            self.mark_dirty()
            self.rebuild_tree()
            self.status_label.setText(f"已删除 {removed} 个步骤，可使用撤销恢复")

    @staticmethod
    def _item_parents(item: QTreeWidgetItem) -> list[QTreeWidgetItem]:
        parents: list[QTreeWidgetItem] = []
        parent = item.parent()
        while parent:
            parents.append(parent)
            parent = parent.parent()
        return parents

    def duplicate_step(self) -> None:
        if self.runner:
            return
        item = self.tree.currentItem()
        step = self._step_for_item(item)
        if not step:
            return
        duplicate = copy.deepcopy(step)
        for child in iter_steps([duplicate]):
            child["id"] = new_id()
        duplicate["name"] = f"{duplicate.get('name', '')} 副本"
        found = self._find_step_list(step["id"])
        if found:
            found[0].insert(found[1] + 1, duplicate)
            self.mark_dirty()
            self.rebuild_tree(duplicate["id"])

    def move_step(self, direction: int) -> None:
        if self.runner:
            return
        item = self.tree.currentItem()
        step = self._step_for_item(item)
        if not step:
            return
        found = self._find_step_list(step["id"])
        if not found:
            return
        target, index = found
        destination = index + direction
        if 0 <= destination < len(target):
            target[index], target[destination] = target[destination], target[index]
            self.mark_dirty()
            self.rebuild_tree(step["id"])

    def open_collaboration(self) -> None:
        CollaborationDialog(self).exec()

    def _adopt_installed_main_config(self) -> None:
        if sys.platform != "win32":
            return
        program_data = Path(os.environ.get("PROGRAMDATA", "")) / "DesktopFlowWorkshop"
        role = str(self.settings.value("collaboration/role", "none"))
        installation = program_data / "installation.json"
        if role == "none" and installation.exists():
            try:
                role = str(json.loads(installation.read_text(encoding="utf-8-sig")).get("role", "none"))
                if role in {"main", "secondary"}:
                    self.settings.setValue("collaboration/role", role)
            except Exception:
                pass
        if role != "main":
            return
        if str(self.settings.value("collaboration/dsn", "")):
            return
        path = program_data / "coordinator.json"
        if not path.exists():
            return
        try:
            config = json.loads(path.read_text(encoding="utf-8-sig"))
            self.settings.setValue("collaboration/dsn", protect_secret(str(config["dsn"])))
            self.settings.setValue("collaboration/admin_token", protect_secret(str(config["admin_token"])))
            self.settings.setValue("collaboration/port", int(config.get("port", SERVICE_PORT)))
            self.settings.setValue("collaboration/host", "127.0.0.1")
            self.settings.setValue("collaboration/main_participates", True)
            self.settings.sync()
        except Exception:
            return

    def show_startup_dialogs(self) -> None:
        role = str(self.settings.value("collaboration/role", "none"))
        if self.secondary_profile and self.settings.status() != QSettings.Status.NoError:
            QMessageBox.warning(self, "副电脑配置不可用", f"请检查配置文件的读写权限：\n{self.settings.fileName()}")
            return
        if role == "none" or ((sys.platform != "win32" or self.secondary_profile)
                              and role == "secondary" and not self.settings.value("collaboration/worker_id", "")):
            CollaborationDialog(self).exec()
        elif role == "main":
            protected = str(self.settings.value("collaboration/dsn", ""))
            if not protected:
                QMessageBox.critical(
                    self,
                    "主电脑自动配置未完成",
                    "请重新运行最新版安装包并选择“主电脑”。安装程序会自动修复，不需要填写数据库信息。",
                )
            else:
                try:
                    self.configure_main_collaboration(
                        unprotect_secret(protected),
                        int(self.settings.value("collaboration/port", SERVICE_PORT)),
                        str(self.settings.value("collaboration/main_participates", "true")).lower() == "true",
                        int(
                            self.settings.value(
                                "collaboration/max_secondaries", DEFAULT_MAX_SECONDARIES
                            )
                        ),
                    )
                except Exception as exc:
                    QMessageBox.critical(self, "主电脑自动启动失败", str(exc))

    def _collaboration_store(self) -> PostgresTaskStore:
        protected = str(self.settings.value("collaboration/dsn", ""))
        if not protected:
            raise RuntimeError("主电脑尚未配置 PostgreSQL 数据库")
        return PostgresTaskStore(unprotect_secret(protected))

    def configure_main_collaboration(
        self,
        dsn: str,
        port: int,
        participates: bool,
        max_secondaries: int = DEFAULT_MAX_SECONDARIES,
    ) -> None:
        if not dsn:
            raise ValueError("数据库连接不能为空")
        store = PostgresTaskStore(dsn, max_secondaries)
        store.initialize()
        self.settings.setValue("collaboration/role", "main")
        self.settings.setValue("collaboration/dsn", protect_secret(dsn))
        self.settings.setValue("collaboration/port", port)
        self.settings.setValue("collaboration/main_participates", participates)
        protected_admin = str(self.settings.value("collaboration/admin_token", ""))
        admin_token = unprotect_secret(protected_admin) if protected_admin else secrets.token_urlsafe(32)
        self.settings.setValue("collaboration/admin_token", protect_secret(admin_token))

        fingerprint = str(self.settings.value("collaboration/fingerprint", ""))
        installed_cert = Path(os.environ.get("PROGRAMDATA", "")) / "DesktopFlowWorkshop" / "coordinator.crt"
        if sys.platform != "win32":
            from posix_host import support_dir

            installed_cert = support_dir() / "host/coordinator.crt"
            if not installed_cert.is_file():
                raise RuntimeError("主电脑证书缺失，请先恢复原主机数据。")
        if not self.coordinator and installed_cert.is_file():
            installed_pin = certificate_fingerprint(installed_cert)
            if fingerprint and installed_pin != fingerprint:
                raise RuntimeError("后台服务证书与原配对信息不一致，请核查原主电脑证书。")
            fingerprint = installed_pin
        client = CoordinatorClient("127.0.0.1", port, fingerprint, admin_token=admin_token)
        try:
            client.health()
        except Exception:
            if installed_cert.is_file() and not self.coordinator:
                raise RuntimeError("主电脑后台服务暂时不可用，请检查协同服务启动状态。已保留原配对信息。")
            if self.coordinator:
                self.coordinator.stop()
            data_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "DesktopFlowWorkshop" / "coordinator"
            if fingerprint and (not (data_dir / "coordinator.crt").is_file()
                                or certificate_fingerprint(data_dir / "coordinator.crt") != fingerprint):
                raise RuntimeError("未找到与原配对一致的协同证书，请恢复后重试。")
            self.coordinator = Coordinator(store, data_dir, port, socket.gethostname(), admin_token)
            self.coordinator.start()
            fingerprint = self.coordinator.fingerprint
        self.settings.setValue("collaboration/fingerprint", fingerprint)
        self.settings.setValue("collaboration/host", "127.0.0.1")
        self.main_admin_client().set_max_workers(max_secondaries)
        self.settings.setValue("collaboration/max_secondaries", max_secondaries)
        if participates:
            if self.settings.value("collaboration/worker_id") or self.settings.value("collaboration/token"):
                self.collaboration_client().stats()
            else:
                admin = self.main_admin_client()
                worker_id, token = admin.create_main_worker(socket.gethostname())
                self.settings.setValue("collaboration/worker_id", worker_id)
                self.settings.setValue("collaboration/token", protect_secret(token))
        self.settings.sync()

    def main_admin_client(self) -> CoordinatorClient:
        protected = str(self.settings.value("collaboration/admin_token", ""))
        if not protected:
            raise RuntimeError("主电脑协同服务尚未配置")
        return CoordinatorClient(
            "127.0.0.1",
            int(self.settings.value("collaboration/port", SERVICE_PORT)),
            str(self.settings.value("collaboration/fingerprint", "")),
            admin_token=unprotect_secret(protected),
        )

    def collaboration_client(self) -> CoordinatorClient:
        role = str(self.settings.value("collaboration/role", "none"))
        if role == "main" and str(self.settings.value("collaboration/main_participates", "true")).lower() != "true":
            raise RuntimeError("主电脑参与执行已关闭")
        protected = str(self.settings.value("collaboration/token", ""))
        worker_id = str(self.settings.value("collaboration/worker_id", ""))
        if role == "none" or not protected or not worker_id:
            raise RuntimeError("本机尚未与主电脑完成密钥配对")
        return CoordinatorClient(
            str(self.settings.value("collaboration/host", "127.0.0.1")),
            int(self.settings.value("collaboration/port", SERVICE_PORT)),
            str(self.settings.value("collaboration/fingerprint", "")),
            worker_id,
            unprotect_secret(protected),
            outbox_path=Path(os.environ.get("LOCALAPPDATA", Path.home()))
            / "DesktopFlowWorkshop"
            / ("pending_results_secondary.outbox" if getattr(self, "secondary_profile", False)
               else "pending_results.outbox"),
        )

    def pair_secondary(self, server: dict[str, Any], code: str, computer_name: str) -> None:
        if not code or not computer_name:
            raise ValueError("本机名称和配对码不能为空")
        check_credential_store()
        client = CoordinatorClient(
            str(server["address"]), int(server["port"]), str(server.get("fingerprint", ""))
        )
        worker_id, token = client.pair(code, computer_name)
        self.settings.setValue("collaboration/role", "secondary")
        self.settings.setValue("collaboration/host", server["address"])
        self.settings.setValue("collaboration/port", server["port"])
        self.settings.setValue("collaboration/fingerprint", server.get("fingerprint", ""))
        self.settings.setValue("collaboration/worker_id", worker_id)
        self.settings.setValue("collaboration/token", protect_secret(token))
        self.settings.sync()

    def list_collaboration_batches(self) -> list[dict[str, Any]]:
        if str(self.settings.value("collaboration/role", "none")) != "main":
            return []
        try:
            return self._collaboration_store().list_batches()
        except Exception:
            return []

    def import_collaboration_excel(self, path: str, batch_name: str, key_columns: list[str]) -> dict[str, Any]:
        if not path or not batch_name or not key_columns:
            raise ValueError("Excel 文件、批次名称和数据唯一键都不能为空")
        _headers, rows = read_excel_rows(path)
        if not rows:
            raise ValueError("Excel 中没有可以导入的数据")
        return self._collaboration_store().import_rows(
            batch_name, workflow_fingerprint(self.project), key_columns, rows
        )

    def export_collaboration_excel(self, batch_id: str, target: str) -> Path:
        rows = self._collaboration_store().export_rows(batch_id)
        if not rows:
            raise ValueError("所选任务批次中没有数据")
        return export_tasks_to_excel(rows, target)

    def requeue_collaboration_review(self, batch_id: str) -> int:
        return self._collaboration_store().requeue_review(batch_id)

    def publish_collaboration_project(self) -> dict[str, Any]:
        if not self.project_dir or not self.save_project():
            raise RuntimeError("请先保存当前项目")
        with tempfile.TemporaryDirectory() as temporary:
            package = create_project_package(self.project_dir, Path(temporary) / "project.zip")
            return self.main_admin_client().publish_project(
                str(self.project.get("id", "")),
                str(self.project.get("name", "未命名流程")),
                workflow_fingerprint(self.project),
                package,
            )

    def download_collaboration_project(self, metadata: dict[str, Any]) -> None:
        default_root = str(
            self.settings.value("collaboration/projects_root", Path.home() / "DesktopFlowProjects")
        )
        root_value = QFileDialog.getExistingDirectory(self, "选择协同项目保存位置", default_root)
        if not root_value or not self._confirm_discard():
            return
        root = Path(root_value)
        self.settings.setValue("collaboration/projects_root", str(root))
        safe_name = safe_filename(str(metadata.get("name", "")).strip(" .") or "协同项目")
        destination = root / safe_name
        if destination.exists() and (destination / PROJECT_FILE).exists():
            try:
                existing = load_project(destination)
            except Exception:
                existing = {}
            if existing.get("id") != metadata.get("id"):
                destination = root / f"{safe_name}_{str(metadata.get('id', ''))[:8]}"
        with tempfile.TemporaryDirectory() as temporary:
            package, _project = self.collaboration_client().download_project(
                str(metadata["id"]), Path(temporary) / "project.zip"
            )
            extract_project_package(package, destination, expected_id=str(metadata["id"]))
        self._open_project_directory(destination)

    def edit_settings(self) -> None:
        dialog = ProjectSettingsDialog(self.project, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            dialog.apply(self.project)
            self.mark_dirty()

    def refresh_global_region_button(self) -> None:
        region = self.project.get("screen", {}).get("region")
        if region:
            self.global_region_btn.setText("全局范围：已设置")
            self.global_region_btn.setToolTip("当前范围：" + ",".join(str(value) for value in region))
        else:
            self.global_region_btn.setText("全局范围：全屏")
            self.global_region_btn.setToolTip("未设置全局范围，使用全部显示器")

    def clear_global_screen_region(self) -> None:
        self.project.setdefault("screen", {})["region"] = None
        self.mark_dirty()
        self.refresh_global_region_button()

    def set_global_screen_region(self) -> None:
        if self.project.get("screen", {}).get("region"):
            answer = QMessageBox.question(
                self,
                "全局屏幕范围",
                "已设置全局范围。\n选择“是”重新框选，选择“否”恢复全屏。",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer == QMessageBox.StandardButton.Cancel:
                return
            if answer == QMessageBox.StandardButton.No:
                self.clear_global_screen_region()
                return
        was_maximized = self.isMaximized()
        self.hide()
        QApplication.processEvents()
        dialog = ScreenCaptureDialog()
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            self.showMaximized() if was_maximized else self.showNormal()
            self.raise_()
            self.activateWindow()
        if not accepted:
            return
        self.project.setdefault("screen", {})["region"] = dialog.global_region()
        self.mark_dirty()
        self.refresh_global_region_button()

    def _load_recent_projects(self) -> list[dict[str, str]]:
        raw = self.settings.value("recent_projects", "[]")
        try:
            records = json.loads(str(raw))
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
        if not isinstance(records, list):
            return []
        return [
            {
                "path": str(record["path"]),
                "name": str(record.get("name", Path(str(record["path"])).name)),
                "opened_at": str(record.get("opened_at", "")),
            }
            for record in records
            if isinstance(record, dict) and record.get("path")
        ][:20]

    def _save_recent_projects(self) -> None:
        self.settings.setValue("recent_projects", json.dumps(self.recent_projects, ensure_ascii=False))
        self.settings.sync()
        self.refresh_sidebar_projects()

    @staticmethod
    def _path_key(value: str | Path) -> str:
        return str(Path(value).resolve()).casefold()

    def _remember_project(self, directory: str | Path) -> None:
        path = Path(directory).resolve()
        record = {
            "path": str(path),
            "name": str(self.project.get("name") or path.name),
            "opened_at": datetime.now().isoformat(timespec="seconds"),
        }
        key = self._path_key(path)
        self.recent_projects = [
            record,
            *(item for item in self.recent_projects if self._path_key(item["path"]) != key),
        ][:20]
        self._save_recent_projects()

    def remove_recent_project(self, path: str) -> None:
        key = self._path_key(path)
        self.recent_projects = [item for item in self.recent_projects if self._path_key(item["path"]) != key]
        self._save_recent_projects()

    def show_recent_projects(self) -> None:
        dialog = RecentProjectsDialog(self.recent_projects, self)
        dialog.remove_requested.connect(self.remove_recent_project)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        if dialog.action == "new":
            self.new_project()
        elif dialog.action == "browse":
            self.open_project()
        elif dialog.action == "recent":
            path = dialog.selected_path()
            if path and self._confirm_discard():
                self._open_project_directory(path)

    def new_project(self) -> None:
        if not self._confirm_discard():
            return
        parent = QFileDialog.getExistingDirectory(self, "选择新项目保存位置", str(Path.home()))
        if not parent:
            return
        name, ok = QInputDialog.getText(self, "新建项目", "项目名称：", text="新自动化流程")
        if not ok or not name.strip():
            return
        safe = safe_filename(name.strip(" .") or "新自动化流程")
        project_dir = Path(parent) / safe
        if project_dir.exists() and (not project_dir.is_dir() or any(project_dir.iterdir())):
            QMessageBox.warning(self, "无法创建", "同名目录已经存在且不为空。")
            return
        try:
            save_project(project_dir, new_project(name.strip()))
        except Exception as exc:
            QMessageBox.critical(self, "创建失败", str(exc))
            return
        self._open_project_directory(project_dir)

    def open_project(self) -> None:
        if not self._confirm_discard():
            return
        directory = QFileDialog.getExistingDirectory(self, "选择包含 project.json 的项目目录", str(Path.home()))
        if not directory:
            return
        self._open_project_directory(Path(directory))

    def _open_project_directory(self, directory: Path) -> bool:
        try:
            project = load_project(directory)
        except Exception as exc:
            QMessageBox.critical(self, "打开失败", str(exc))
            return False
        self.project = project
        self.project_dir = directory.resolve()
        self.current_file = self.project_dir / PROJECT_FILE
        self._last_error_screenshot = None
        self.error_screenshot_btn.hide()
        self.metrics_label.setText("错误 0｜跳过 0")
        self._set_task_progress()
        self.dirty = False
        self._reset_history()
        self.rebuild_tree()
        self.update_title()
        self._remember_project(self.project_dir)
        self.status_label.setText("项目已打开")
        return True

    def ensure_project_dir(self) -> bool:
        if self.project_dir:
            return True
        parent = QFileDialog.getExistingDirectory(self, "选择项目保存位置", str(Path.home()))
        if not parent:
            return False
        name = safe_filename(str(self.project.get("name", "")).strip(" .") or "未命名流程")
        project_dir = Path(parent) / name
        if project_dir.exists() and (not project_dir.is_dir() or any(project_dir.iterdir())):
            project_dir = Path(parent) / f"{name}_{datetime.now():%Y%m%d_%H%M%S_%f}"
        self.project_dir = project_dir
        return True

    def save_project(self) -> bool:
        if not self.ensure_project_dir():
            return False
        try:
            self.current_file = save_project(self.project_dir, self.project)
            self._history_current = self._snapshot_project()
            self.dirty = False
            self.update_title()
            self.status_label.setText(f"已保存：{self.current_file}")
            return True
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", str(exc))
            return False

    def save_project_silently(self) -> None:
        if self.project_dir and self.dirty and not self.runner:
            try:
                self.current_file = save_project(self.project_dir, self.project)
                self.dirty = False
                self._history_current = self._snapshot_project()
                self.update_title()
                self.status_label.setText(f"已自动保存：{datetime.now():%H:%M:%S}")
            except Exception as exc:
                self.status_label.setText(f"自动保存失败：{exc}")

    def validate_flow(self, project: dict[str, Any] | None = None, show_success: bool = True) -> bool:
        target = project or self.project
        errors = validate_project(target, self.project_dir)
        if errors:
            QMessageBox.warning(self, "发现需要处理的问题", "\n".join(f"• {item}" for item in errors))
            self.status_label.setText(f"验证失败｜{len(errors)} 个问题")
            return False
        if show_success:
            QMessageBox.information(self, "验证通过", "流程配置完整，可以运行。")
        self.status_label.setText("验证通过")
        return True

    def handle_run_shortcut(self) -> None:
        if self.runner:
            self.stop_run()
        elif not self.recording and not self.queue_active and self.isActiveWindow():
            self.start_run()

    def start_run(self) -> None:
        if self.runner or self.recording or self.queue_active:
            return
        if not self.project.get("steps"):
            QMessageBox.information(self, "没有步骤", "请先添加至少一个操作步骤。")
            return
        if not self.save_project() or not self.validate_flow(show_success=False):
            return
        self._launch_runner(copy.deepcopy(self.project), "完整流程")

    def _launch_runner(
        self,
        project: dict[str, Any],
        label: str,
        run_dir: Path | None = None,
        scheduled: bool = False,
        single_step: bool = False,
    ) -> None:
        collaboration = None
        collaborative_loops = [
            step
            for step in iter_steps(project.get("steps", []), enabled_only=True)
            if step.get("type") == "loop" and step.get("source_mode") == "collaboration"
        ]
        if run_dir is None:
            for loop in collaborative_loops:
                original = self._find_step(loop["id"])
                if original and loop["children"] != original["children"]:
                    QMessageBox.warning(
                        self, "协同任务需要完整步骤",
                        "仅运行部分步骤会把未处理完的数据标记为完成。请选中整个协同循环测试一条任务，或使用本地 Excel 调试子步骤。",
                    )
                    return
        if collaborative_loops:
            try:
                collaboration = self.collaboration_client()
                collaboration.stats()
            except Exception as exc:
                QMessageBox.warning(self, "无法连接协同服务", str(exc))
                return
        if not self._set_keep_awake(True):
            QMessageBox.critical(
                self,
                "无法保持电脑唤醒",
                "无法阻止电脑自动睡眠。流程尚未启动，请检查系统电源策略后重试。",
            )
            return
        self.runner = RunnerThread(run_dir or self.project_dir, project, collaboration)
        if collaboration and run_dir is None:
            self.runner.executor.collaboration_fingerprint = workflow_fingerprint(self.project)
            self.runner.executor.single_step = single_step
        self._last_error_screenshot = None
        self.error_screenshot_btn.hide()
        self.runner.event.connect(self.on_run_event)
        self.runner.finished.connect(self.on_thread_finished)
        self.run_btn.setEnabled(False)
        self.validate_btn.setEnabled(False)
        self.pause_btn.setEnabled(True)
        self.stop_btn.setEnabled(True)
        self.paused = False
        self.pause_reason = ""
        run_settings = project.get("settings", {})
        self.run_settings = run_settings
        self.scheduled_run = scheduled or bool(
            run_settings.get("schedule_enabled") and run_settings.get("schedule_windows")
        )
        self.breakpoint_active = False
        self.breakpoint_bar.hide()
        self.status_label.setText(f"准备运行：{label}｜已阻止自动睡眠和息屏")
        self.metrics_label.setText("错误 0｜跳过 0")
        self._set_task_progress()
        self.estimate = TaskEstimate()
        self._refresh_estimate()
        windows = run_settings.get("schedule_windows") or []
        if self.scheduled_run and windows and not active_schedule_window(datetime.now(), windows):
            self.paused = True
            self.pause_reason = "schedule"
            self._set_pause_appearance(True)
            self.runner.executor.request_pause()
            self.status_label.setText("当前不在运行时段，等待进入运行时段")
        self.showMinimized()
        self.runner.start()

    def _selected_run_steps(self, target_id: str, from_here: bool) -> list[dict[str, Any]] | None:
        def first_data_row(loop: dict[str, Any]) -> int:
            return max(int(loop.get("header_row") or 1) + 1, int(loop.get("start_row") or 2))

        def find(steps: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
            for index, step in enumerate(steps):
                if step.get("id") == target_id:
                    if from_here:
                        return copy.deepcopy(steps[index:])
                    selected = copy.deepcopy(step)
                    if selected.get("type") == "loop":
                        selected["end_row"] = first_data_row(selected)
                    return [selected]
                if step.get("type") == "loop":
                    nested = find(step.get("children", []))
                    if nested is not None:
                        wrapper = copy.deepcopy(step)
                        wrapper["children"] = nested
                        if not from_here:
                            wrapper["end_row"] = first_data_row(wrapper)
                        return [wrapper, *copy.deepcopy(steps[index + 1:])] if from_here else [wrapper]
                elif step.get("type") == "image_check":
                    for branch_name, other_name in (("found_steps", "missing_steps"), ("missing_steps", "found_steps")):
                        nested = find(step.get(branch_name, []))
                        if nested is not None:
                            wrapper = copy.deepcopy(step)
                            wrapper[branch_name] = nested
                            wrapper[other_name] = []
                            return [wrapper, *copy.deepcopy(steps[index + 1:])] if from_here else [wrapper]
            return None

        return find(self.project.get("steps", []))

    def test_selected_step(self) -> None:
        if self.runner or self.recording or self.queue_active:
            return
        step = self._step_for_item(self.tree.currentItem())
        if not step:
            QMessageBox.information(self, "请选择步骤", "请先选择需要测试的步骤。")
            return
        if not self.save_project():
            return
        run_project = copy.deepcopy(self.project)
        run_project["steps"] = self._selected_run_steps(step["id"], False) or []
        run_project["settings"]["schedule_enabled"] = False
        if self.validate_flow(run_project, show_success=False):
            self._launch_runner(run_project, f"测试“{step.get('name')}”", single_step=True)

    def run_from_selected(self) -> None:
        if self.runner or self.recording or self.queue_active:
            return
        step = self._step_for_item(self.tree.currentItem())
        if not step:
            QMessageBox.information(self, "请选择步骤", "请先选择运行起点。")
            return
        if not self.save_project():
            return
        run_project = copy.deepcopy(self.project)
        run_project["steps"] = self._selected_run_steps(step["id"], True) or []
        run_project["settings"]["schedule_enabled"] = False
        if self.validate_flow(run_project, show_success=False):
            self._launch_runner(run_project, f"从“{step.get('name')}”开始")

    def toggle_recording(self) -> None:
        if self.runner or self.queue_active:
            return
        if self.recording:
            self.stop_recording()
            return
        self.record_target, _index = self._insertion_target()
        self.recording = True
        self.record_btn.setText("停止录制 F10")
        self.record_btn.setIcon(command_icon(0xE71A, fallback="■"))
        self.status_label.setText("正在录制操作｜按 F10 停止并生成步骤")
        self.recorder.start()
        self.showMinimized()

    def stop_recording(self) -> None:
        if not self.recording:
            return
        events = self.recorder.stop()
        self.recording = False
        self.record_btn.setText("开始录制")
        self.record_btn.setIcon(command_icon(0xE7C8, fallback="●"))
        generated: list[dict[str, Any]] = []
        for event in events:
            if event["type"] == "text" and generated and generated[-1]["type"] == "text" and event["delay"] < 1:
                generated[-1]["text"] += event["text"]
                continue
            step = default_step(event["type"])
            step["before_wait"] = round(min(30.0, float(event.get("delay", 0))), 2)
            if event["type"] == "click":
                step.update({"x": event["x"], "y": event["y"], "button": event["button"], "target_mode": "fixed"})
            elif event["type"] == "text":
                step["text"] = event["text"]
            elif event["type"] == "hotkey":
                step["keys"] = event["keys"]
            generated.append(step)
        if self.record_target is not None:
            self.record_target.extend(generated)
        self.record_target = None
        if generated:
            self.mark_dirty()
            self.rebuild_tree(generated[0]["id"])
            self.status_label.setText(f"录制完成｜已生成 {len(generated)} 个步骤")
        else:
            self.status_label.setText("录制结束｜没有捕获到操作")
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def check_schedule(self, now: datetime | None = None) -> None:
        if not self.runner or not self.scheduled_run:
            return
        settings = self.run_settings if self.run_settings is not None else self.project.get("settings", {})
        now = now or datetime.now()
        windows = settings.get("schedule_windows") or []
        if windows:
            active_key = active_schedule_window(now, windows)
            if active_key:
                self.last_schedule_key = active_key
                if self.pause_reason == "schedule":
                    self.pause_reason = ""
                    self.paused = False
                    self._set_pause_appearance(False)
                    self.runner.executor.resume()
                    self.status_label.setText("已进入运行时段，从下一行继续")
            elif not self.pause_reason:
                self.pause_reason = "schedule"
                self.paused = True
                self._set_pause_appearance(True)
                self.runner.executor.request_pause()
                self.status_label.setText("当前循环完成后暂停，等待下个运行时段")
            return

    def _set_pause_appearance(self, paused: bool) -> None:
        self.pause_btn.setText("继续 F8" if paused else "暂停 F8")
        self.pause_btn.setIcon(command_icon(0xE768, fallback="▶") if paused else command_icon(0xE769, fallback="Ⅱ"))

    def toggle_pause(self) -> None:
        if not self.runner:
            return
        if self.paused and self.scheduled_run and self.run_settings:
            windows = self.run_settings.get("schedule_windows", [])
            if windows and not active_schedule_window(datetime.now(), windows):
                self.status_label.setText("当前不在运行时段，暂不能继续")
                return
        if not self.paused:
            self.paused = True
            self.pause_reason = "manual"
            self.runner.executor.request_pause()
            self._set_pause_appearance(True)
            self.status_label.setText("已请求暂停，将在当前循环完成后暂停")
        else:
            self.paused = False
            self.pause_reason = ""
            self._set_pause_appearance(False)
            if self.breakpoint_active:
                self.breakpoint_active = False
                self.breakpoint_bar.hide()
                self.status_label.setText("正在从断点继续……")
                self.showMinimized()
                QTimer.singleShot(300, self._resume_runner)
            else:
                self.runner.executor.resume()

    def _resume_runner(self) -> None:
        if self.runner and not self.paused:
            self.runner.executor.resume()

    def stop_run(self) -> None:
        if self.queue_active:
            self.pending_projects.clear()
            self.queue_active = False
        if self.runner:
            self.runner.executor.request_stop()
            self.stop_btn.setEnabled(False)
            self.status_label.setText("正在安全停止……")

    def _refresh_estimate(self) -> None:
        estimate = self.estimate
        if estimate is None:
            return
        tick = time.monotonic()
        self.elapsed_label.setText(f"已运行 {format_duration(estimate.elapsed_seconds(tick))}")
        remaining = estimate.remaining_seconds(tick, freeze_paused=True)
        remaining_text = format_duration(math.ceil(remaining)) if remaining is not None else "--:--:--"
        if estimate.paused_at is not None:
            text = "预计完成 · 已暂停"
        elif estimate.total and estimate.processed >= estimate.total and estimate.unit:
            text = "正在收尾"
            remaining_text = "00:00:00"
        else:
            text = "预计完成 · 估算中"
            if remaining is not None:
                now = datetime.now()
                windows = (self.run_settings or {}).get("schedule_windows", []) if self.scheduled_run else []
                finish = estimated_finish(now, remaining, windows)
                if finish is not None:
                    days = (finish.date() - now.date()).days
                    date = {0: "", 1: "明天 "}.get(days, f"{finish:%m/%d} ")
                    text = f"预计完成 {date}{finish:%H:%M:%S}"
        self.remaining_label.setText(f"预计剩余 {remaining_text}")
        if self.estimate_label.text() != text:
            self.estimate_label.setText(text)

    def _set_task_progress(self, unit: str = "", processed: int = 0, total: int = 0, tick: float | None = None) -> None:
        if not unit:
            self.estimate = None
            self.elapsed_label.setText("已运行 00:00:00")
            self.remaining_label.setText("预计剩余 --:--:--")
            self.remaining_label.show()
            self.estimate_label.setText("预计完成 --:--:--")
            self.estimate_label.setToolTip("根据当前任务的平均处理速度估算，扣除暂停时间，并按本机运行时段顺延")
            self.estimate_label.show()
        else:
            if self.estimate is None:
                self.estimate = TaskEstimate()
            self.estimate.update(unit, processed, total, tick if tick is not None else time.monotonic())
            self._refresh_estimate()
        percent = processed * 100 // total if total else 0
        self.progress_count.setText(f"{unit} {processed}/{total}" if unit else "任务进度")
        self.task_progress.setValue(percent)
        self.progress_percent.setText(f"{percent}%")
        hint = {
            "步骤": "本次运行已处理的主步骤，禁用步骤不计入总数",
            "行": "本次 Excel 外层循环已处理的行数，包含跳过的行",
            "批次": "主电脑确认的已完成和已跳过记录，包含所有参与电脑",
        }.get(unit, "运行后显示当前任务进度")
        if self.task_progress.toolTip() != hint:
            for widget in (self.progress_count, self.task_progress, self.progress_percent):
                widget.setToolTip(hint)

    def on_run_event(self, event: str, data: dict[str, Any]) -> None:
        if self.estimate is not None:
            if event in ("schedule_pause", "breakpoint") or (event == "status" and data.get("status") == "paused"):
                self.estimate.pause(data.get("tick", time.monotonic()))
                self._refresh_estimate()
            elif event == "schedule_resume" or (event == "status" and data.get("status") == "running"):
                self.estimate.resume(data.get("tick", time.monotonic()))
                self._refresh_estimate()
        if event == "schedule_pause":
            self.check_schedule()
        elif event == "countdown":
            self.status_label.setText(f"{data['seconds']} 秒后开始｜F9 可停止")
        elif event == "status":
            if not (self.breakpoint_active and data.get("status") == "paused"):
                self.status_label.setText(data.get("message", ""))
        elif event == "breakpoint":
            self.paused = True
            self.pause_reason = "breakpoint"
            self.breakpoint_active = True
            self._set_pause_appearance(True)
            name = data.get("message", "断点")
            self.breakpoint_label.setText(f"◆ 已到达断点：{name}｜检查当前状态后继续")
            self.breakpoint_bar.show()
            item = self.item_by_id.get(data.get("step_id"))
            if item:
                self.tree.setCurrentItem(item)
                self.tree.scrollToItem(item)
            self.status_label.setText("调试暂停｜点击“继续运行”或按 F8；按 F9 停止")
            self._restore_main_window()
        elif event == "progress":
            self._set_task_progress(data["unit"], data["processed"], data["total"], data.get("tick"))
        elif event == "iteration":
            self.status_label.setText(
                f"协同任务｜源表第 {data['row']} 行" if data.get("collaborative")
                else f"Excel 第 {data['row']} 行｜循环 {data['index']}/{data['total']}"
            )
        elif event == "step":
            item = self.item_by_id.get(data.get("step_id"))
            states = {
                "running": ("● 执行中", "#333333"),
                "success": ("✓ 完成", "#474747"),
                "error": ("× 失败", "#202020"),
                "retry": ("↻ 重试", "#555555"),
                "disabled": ("○ 已禁用", "#707070"),
            }
            if item and data.get("state") in states:
                text, color = states[data["state"]]
                item.setText(1, text)
                item.setForeground(1, QColor(color))
                if data.get("state") == "running":
                    self.tree.scrollToItem(item)
            if data.get("state") == "running":
                self.status_label.setText(f"当前步骤：{data.get('message', '')}")
        elif event == "finished":
            self.finish_run_ui(data)

    def on_thread_finished(self) -> None:
        self._set_keep_awake(False)
        if self.runner and not self.runner.isRunning():
            self.runner.deleteLater()
            self.runner = None
            self.run_settings = None
            if self.dirty and self.project_dir:
                self.autosave.start(500)
            if self.queue_active:
                if self.pending_projects:
                    QTimer.singleShot(300, self._start_next_queued_project)
                    return
                else:
                    self.queue_active = False
                    self.status_label.setText("多流程队列已全部完成")
            self._restore_main_window()

    def _set_keep_awake(self, enabled: bool) -> bool:
        if sys.platform != "win32":
            if not enabled:
                if self._awake_process is not None:
                    process, self._awake_process = self._awake_process, None
                    process.closeWriteChannel()
                    if sys.platform == "darwin":
                        process.terminate()
                    else:
                        QProcess.execute("xdg-screensaver", ["resume", str(int(self.winId()))])
                    process.waitForFinished(1000)
                    process.deleteLater()
                return True
            if self._awake_process is not None:
                return True
            process = QProcess(self)
            if sys.platform == "darwin":
                process.start("/usr/bin/caffeinate", ["-di", "-w", str(os.getpid())])
            else:
                process.start("systemd-inhibit", ["--what=idle:sleep", "--why=桌面流程执行中", "/bin/cat"])
            if not process.waitForStarted(2000) or process.waitForFinished(150):
                process.deleteLater()
                return False
            if sys.platform.startswith("linux"):
                QProcess.execute("xdg-screensaver", ["suspend", str(int(self.winId()))])
            self._awake_process = process
            return True
        flags = 0x80000000 | (0x00000001 | 0x00000002 if enabled else 0)
        try:
            return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
        except (AttributeError, OSError):
            return False

    def _restore_main_window(self) -> None:
        self.setWindowState(Qt.WindowState.WindowNoState)
        self.show()
        if sys.platform == "win32":
            handle = int(self.winId())
            ctypes.windll.user32.ShowWindow(handle, 9)  # SW_RESTORE
            ctypes.windll.user32.SetForegroundWindow(handle)
        self.raise_()
        self.activateWindow()
        QApplication.alert(self, 0)

    def finish_run_ui(self, data: dict[str, Any]) -> None:
        self._set_keep_awake(False)
        if self.estimate is not None:
            elapsed = self.estimate.elapsed_seconds(data.get("tick", time.monotonic()))
            self.elapsed_label.setText(f"已运行 {format_duration(elapsed)}")
        self.remaining_label.hide()
        self.estimate = None
        self.estimate_label.setToolTip("")
        if data.get("status") == "completed":
            self.estimate_label.setText(f"本机结束 {datetime.now():%H:%M:%S}")
        else:
            self.estimate_label.clear()
            self.estimate_label.hide()
        if self.queue_active and data.get("status") != "completed":
            self.pending_projects.clear()
            self.queue_active = False
        status_text = {"completed": "执行完成", "stopped": "已停止", "failed": "执行失败"}.get(
            data.get("status"), "运行结束"
        )
        self._last_error_screenshot = None
        self.error_screenshot_btn.hide()
        error_time = str(data.get("error_time", "")).strip()
        loop_context = format_failure_loop_context(data.get("failure_loop_context"))
        loop_text = f"失败循环：{loop_context}｜" if loop_context else ""
        if data.get("status") == "failed" and error_time:
            try:
                error_time = datetime.fromisoformat(error_time).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
            self.status_label.setText(
                f"执行失败时间：{error_time}｜{loop_text}{data.get('message', '')}"
            )
        elif data.get("status") == "failed" and loop_context:
            self.status_label.setText(f"执行失败｜{loop_text}{data.get('message', '')}")
        else:
            self.status_label.setText(f"{status_text}｜{data.get('message', '')}")
        screenshot_path = Path(str(data.get("error_screenshot_path", "")))
        if data.get("status") == "failed" and str(data.get("error_screenshot_path", "")).strip() and screenshot_path.is_file():
            self._last_error_screenshot = screenshot_path
            self.error_screenshot_btn.show()
        self.metrics_label.setText(f"错误 {data.get('errors', 0)}｜跳过 {data.get('skipped', 0)}")
        self.run_btn.setEnabled(True)
        self.validate_btn.setEnabled(True)
        self.pause_btn.setEnabled(False)
        self._set_pause_appearance(False)
        self.stop_btn.setEnabled(False)
        self.paused = False
        self.pause_reason = ""
        self.scheduled_run = False
        self.breakpoint_active = False
        self.breakpoint_bar.hide()
        if not self.queue_active or data.get("status") != "completed":
            self._restore_main_window()
        if data.get("status") == "failed":
            QMessageBox.critical(self, "流程执行失败", data.get("message", "未知错误"))

    def open_error_screenshot(self) -> None:
        path = self._last_error_screenshot
        if not path or not path.is_file():
            self._last_error_screenshot = None
            self.error_screenshot_btn.hide()
            QMessageBox.warning(self, "截图不存在", "报错截图已被移动或删除。")
            return
        if sys.platform == "win32":
            QProcess.startDetached("explorer.exe", [f"/select,{path}"])
        elif sys.platform == "darwin":
            QProcess.startDetached("/usr/bin/open", ["-R", str(path)])
        else:
            QProcess.startDetached("xdg-open", [str(path.parent)])

    def capture_for_step(self, mode: str) -> None:
        step = self.inspector.step
        if not step:
            return
        if mode == "template" and not self.ensure_project_dir():
            return
        self.hide()
        QTimer.singleShot(250, lambda: self._show_capture(mode, step))

    def _show_capture(self, mode: str, step: dict[str, Any]) -> None:
        dialog = ScreenCaptureDialog()
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        self.show()
        self.raise_()
        self.activateWindow()
        if not accepted:
            return
        if mode == "region":
            step["region"] = dialog.global_region()
        else:
            template_dir = self.project_dir / "assets" / "templates"
            template_dir.mkdir(parents=True, exist_ok=True)
            target = template_dir / f"template_{datetime.now():%Y%m%d_%H%M%S_%f}.png"
            if not dialog.selected_pixmap().save(str(target), "PNG"):
                QMessageBox.critical(self, "保存失败", "无法保存模板截图。")
                return
            value = project_relative_path(self.project_dir, target)
            if not str(step.get("image", "")).strip():
                step["image"] = value
            elif value not in step.setdefault("images", []):
                step["images"].append(value)
            step["region"] = None
        self.mark_dirty()
        self.inspector.set_step(step)
        if mode == "template":
            self.status_label.setText(f"模板已保存：{value}")

    def preview_template(self, value: str | Path | None = None) -> None:
        step = self.inspector.step
        if not step or not self.project_dir:
            QMessageBox.information(self, "无法预览", "请先保存项目并选择模板图片。")
            return
        values = template_paths(step)
        path = Path(value) if value else (resolve_project_path(self.project_dir, values[0]) if values else None)
        if not path or not path.exists():
            QMessageBox.warning(self, "无法预览", "模板图片不存在，请重新选择或截取。")
            return
        try:
            TemplatePreviewDialog(path, self).exec()
        except Exception as exc:
            QMessageBox.critical(self, "预览失败", str(exc))

    def pick_mouse_position(self) -> None:
        step = self.inspector.step
        if not step:
            return
        dialog = CoordinatePickerDialog()
        was_maximized = self.isMaximized()
        self.showMinimized()
        QApplication.processEvents()
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            self.showMaximized() if was_maximized else self.showNormal()
            self.raise_()
            self.activateWindow()
        if accepted:
            step["x"], step["y"] = dialog.position.x(), dialog.position.y()
            self.mark_dirty()
            self.inspector.set_step(step)
            self.status_label.setText(f"坐标拾取完成：X={dialog.position.x()}，Y={dialog.position.y()}")

    def test_image(self) -> None:
        step = self.inspector.step
        if not step or not self.project_dir:
            QMessageBox.information(self, "无法测试", "请先保存项目并选择模板图片。")
            return
        try:
            executor = WorkflowExecutor(self.project_dir, self.project)
            box = executor._locate(step)
            if box is None:
                QMessageBox.information(self, "识别结果", "当前屏幕范围内未找到该图片。")
            else:
                self.status_label.setText(
                    f"图片匹配成功：X={int(box.left)}，Y={int(box.top)}，宽={int(box.width)}，高={int(box.height)}"
                )
                MatchPreviewOverlay(box, self).exec()
        except Exception as exc:
            QMessageBox.critical(self, "识别失败", str(exc))

    def preview_excel(self) -> None:
        step = self.inspector.step
        if not step or not self.project_dir:
            QMessageBox.information(self, "无法预览", "请先保存项目并选择 Excel 文件。")
            return
        try:
            from openpyxl import load_workbook

            path = Path(step.get("excel_file", ""))
            path = path if path.is_absolute() else self.project_dir / path
            workbook = load_workbook(path, read_only=True, data_only=True)
            with closing(workbook):
                sheet_name = str(step.get("sheet", "")).strip()
                sheet = workbook[sheet_name] if sheet_name else workbook.active
                header_row = max(1, int(step.get("header_row", 1) or 1))
                headers = set(excel_headers(sheet, header_row)) - {""}
                rows = list(sheet.iter_rows(min_row=header_row, max_row=min(sheet.max_row, header_row + 9), values_only=True))
                sheet_title = sheet.title
            dialog = QDialog(self)
            dialog.setWindowTitle(f"Excel 预览 — {sheet_title}")
            dialog.resize(800, 420)
            layout = QVBoxLayout(dialog)
            selected = [str(item) for item in step.get("columns", [])]
            missing = [item for item in selected if item not in headers]
            if missing:
                check_text = "列名校验失败：缺少 " + "、".join(missing)
                check_color = "#222222"
            else:
                check_text = f"列名校验通过｜共 {len(headers)} 列"
                check_color = "#555555"
            check = QLabel(check_text)
            check.setStyleSheet(f"color: {check_color}; font-weight: 700; padding: 6px;")
            layout.addWidget(check)
            table = QTableWidget(len(rows), max((len(row) for row in rows), default=0))
            for row_index, row in enumerate(rows):
                for column_index, value in enumerate(row):
                    table.setItem(row_index, column_index, QTableWidgetItem("" if value is None else str(value)))
            table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
            layout.addWidget(table)
            close = QPushButton("关闭")
            close.clicked.connect(dialog.accept)
            layout.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)
            dialog.exec()
        except Exception as exc:
            QMessageBox.critical(self, "Excel 预览失败", str(exc))

    def open_runs(self) -> None:
        if not self.project_dir:
            QMessageBox.information(self, "没有运行记录", "当前项目尚未保存。")
            return
        runs = self.project_dir / "runs"
        runs.mkdir(exist_ok=True)
        if sys.platform == "win32":
            os.startfile(runs)
        else:
            QProcess.startDetached("/usr/bin/open" if sys.platform == "darwin" else "xdg-open", [str(runs)])

    def open_project_queue(self) -> None:
        if self.runner or self.recording or self.queue_active:
            return
        dialog = ProjectQueueDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.pending_projects = dialog.project_paths()
        if not self.pending_projects:
            QMessageBox.information(self, "队列为空", "请至少添加一个自动化项目。")
            return
        self.queue_active = True
        self._start_next_queued_project()

    def _start_next_queued_project(self) -> None:
        if not self.queue_active or self.runner:
            return
        if not self.pending_projects:
            self.queue_active = False
            self.status_label.setText("多流程队列已全部完成")
            return
        directory = self.pending_projects.pop(0)
        try:
            project = load_project(directory)
            errors = validate_project(project, directory)
            if errors:
                raise ValueError("；".join(errors))
            self._launch_runner(project, f"队列项目“{project.get('name')}”", directory)
            if self.runner is None:
                self.queue_active = False
                self.pending_projects.clear()
                self.status_label.setText("队列已停止，项目启动失败")
        except Exception as exc:
            QMessageBox.warning(self, "队列项目已跳过", f"{directory}\n{exc}")
            QTimer.singleShot(100, self._start_next_queued_project)

    def _confirm_discard(self) -> bool:
        if self.runner or self.recording or self.queue_active:
            self.status_label.setText("请先停止运行或录制，再切换项目")
            return False
        if not self.dirty:
            return True
        return self.save_project()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.runner:
            QMessageBox.warning(self, "流程仍在运行", "请先停止当前流程，再退出程序。")
            event.ignore()
            return
        if self.recording:
            self.stop_recording()
        if self.queue_active and not self.runner:
            self.stop_run()
        if not self._confirm_discard():
            event.ignore()
            return
        if self.coordinator:
            self.coordinator.stop()
        if self.isVisible():
            self._save_workspace_layout()
        self.hotkeys.close_listener()
        event.accept()


def enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def install_chinese_translations(app: QApplication) -> bool:
    QLocale.setDefault(QLocale("zh_CN"))
    translator = QTranslator(app)
    translation = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)) / "qtbase_zh_CN.qm"
    if not translator.load(str(translation)):
        return False
    app.installTranslator(translator)
    app.qt_chinese_translator = translator
    return True


def main() -> int:
    enable_dpi_awareness()
    if sys.platform == "darwin":
        QApplication.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeMenuBar)
    app = QApplication(sys.argv)
    install_chinese_translations(app)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("DesktopFlowWorkshop")
    if sys.platform in ("darwin", "linux"):
        from posix_setup import setup_on_open

        if not setup_on_open(QSettings("DesktopFlowWorkshop", APP_NAME)):
            return 0
    if APP_ICON_PATH.exists():
        app.setWindowIcon(QIcon(str(APP_ICON_PATH)))
    window = MainWindow(secondary_profile=sys.platform == "win32" and "--secondary" in sys.argv)
    window.show()
    QTimer.singleShot(150, window.show_startup_dialogs)
    return app.exec()


if __name__ == "__main__":
    if "--package-check" in sys.argv:
        import cv2
        import cryptography
        import openpyxl
        import psycopg
        import pyautogui
        import pyperclip
        import rapidocr_onnxruntime

        for name in ("app_icon.ico", "spin_up.svg", "spin_down.svg"):
            if not (APP_ICON_PATH.parent / name).is_file():
                raise FileNotFoundError(name)
        raise SystemExit(0)
    if "--coordinator" in sys.argv:
        sys.argv.remove("--coordinator")
        from coordinator_service import main as coordinator_main

        raise SystemExit(coordinator_main())
    raise SystemExit(main())
