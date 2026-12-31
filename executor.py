from __future__ import annotations

import csv
import json
import logging
import os
import sys
import threading
import time
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, NamedTuple

from collaboration import CollaborationError, workflow_fingerprint
import platform_support

from core import (
    active_schedule_window,
    excel_headers,
    intersect_regions,
    parse_hotkey,
    parse_region,
    point_in_region,
    render_variables,
    resolve_project_path,
    safe_filename,
    save_workbook,
    template_paths,
    iter_steps,
    validate_project,
)


EventCallback = Callable[[str, dict[str, Any]], None]


_ocr_lock = threading.Lock()


@lru_cache(maxsize=2)
def _load_ocr(original_scale: bool) -> Any:
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as exc:
        raise RuntimeError("OCR 组件未安装，请重新安装桌面流程工坊") from exc
    # 默认检测器将短边放大到 736 像素。对局部截图控制放大倍数，保留原图用于识字。
    return RapidOCR(
        det_limit_side_len=736 if original_scale else 224,
        intra_op_num_threads=min(4, os.cpu_count() or 1),
        inter_op_num_threads=1,
    )


def _recognize(image: Any, original_scale: bool) -> Any:
    # 多次启动流程复用模型，检测器内部有可变状态。每次仍识别本次截图。
    with _ocr_lock:
        return _load_ocr(original_scale)(image)[0]


class WorkflowStopped(Exception):
    pass


class StepFailed(RuntimeError):
    """A child step already logged the underlying failure."""


class SkipIteration(Exception):
    def __init__(self, reason: str, step_name: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.step_name = step_name


class StopLoop(Exception):
    pass


@dataclass
class RunResult:
    status: str
    message: str
    run_dir: Path
    errors: int = 0
    skipped: int = 0
    error_time: str = ""
    error_screenshot_path: str = ""
    failure_loop_context: list[dict[str, Any]] = field(default_factory=list)


class ScreenBox(NamedTuple):
    left: int
    top: int
    width: int
    height: int


class RunLogger:
    def __init__(self, project_dir: Path, project_name: str, settings: dict[str, Any] | None = None) -> None:
        self.run_id = datetime.now().strftime("%Y-%m-%d_%H%M%S_%f")
        self.run_dir = project_dir / "runs" / self.run_id
        self.screenshot_dir = self.run_dir / "screenshots"
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.run_dir / "events.jsonl"
        self.skipped_path = self.run_dir / "skipped_rows.csv"
        self.summary_path = self.run_dir / "summary.json"
        self.started_at = datetime.now()
        self.project_name = project_name
        settings = settings or {}
        self.sensitive_columns = {str(item).strip() for item in settings.get("sensitive_columns", []) if str(item).strip()}
        self.mask_keep_last = max(0, int(settings.get("mask_keep_last", 4) or 0))
        self.errors = 0
        self.skipped = 0
        self._log = logging.getLogger(f"desktop_automation.{self.run_id}")
        self._log.setLevel(logging.INFO)
        self._log.propagate = False
        handler = logging.FileHandler(self.run_dir / "run.log", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
        self._log.addHandler(handler)

    def event(self, event: str, **data: Any) -> None:
        data = self._mask_mapping(data)
        record = {
            "time": datetime.now().isoformat(timespec="milliseconds"),
            "event": event,
            **data,
        }
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        level = logging.ERROR if event == "step_error" else logging.INFO
        self._log.log(level, "%s | %s", event, json.dumps(data, ensure_ascii=False, default=str))

    def error(self, step: dict[str, Any], message: str) -> None:
        self.errors += 1
        self.event("step_error", step_id=step.get("id"), step=step.get("name"), message=message)

    def skipped_row(self, context: dict[str, Any], reason: str, step_name: str) -> None:
        self.skipped += 1
        exists = self.skipped_path.exists()
        with self.skipped_path.open("a", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=["时间", "Excel行号", "循环序号", "步骤", "原因", "数据"],
            )
            if not exists:
                writer.writeheader()
            writer.writerow(
                {
                    "时间": datetime.now().isoformat(timespec="seconds"),
                    "Excel行号": context.get("循环.行号", ""),
                    "循环序号": context.get("循环.序号", ""),
                    "步骤": step_name,
                    "原因": reason,
                    "数据": json.dumps(
                        self._mask_mapping({key: value for key, value in context.items() if not key.startswith("循环.")}),
                        ensure_ascii=False,
                        default=str,
                    ),
                }
            )
        self.event(
            "iteration_skipped",
            row=context.get("循环.行号"),
            iteration=context.get("循环.序号"),
            step=step_name,
            reason=reason,
        )

    def _mask_mapping(self, value: Any, parent_key: str = "") -> Any:
        if isinstance(value, dict):
            masked = {key: self._mask_mapping(item, str(key)) for key, item in value.items()}
            if str(value.get("column", "")) in self.sensitive_columns and "value" in value:
                masked["value"] = self._mask_scalar(value["value"])
            return masked
        if isinstance(value, list):
            return [self._mask_mapping(item, parent_key) for item in value]
        if parent_key in self.sensitive_columns:
            return self._mask_scalar(value)
        return value

    def _mask_scalar(self, value: Any) -> str:
        text = str(value)
        keep = min(self.mask_keep_last, len(text))
        return "*" * max(0, len(text) - keep) + text[-keep:] if keep else "*" * len(text)

    def finish(
        self,
        status: str,
        message: str,
        error_time: str = "",
        failure_loop_context: list[dict[str, Any]] | None = None,
    ) -> None:
        ended = datetime.now()
        summary = {
            "run_id": self.run_id,
            "project": self.project_name,
            "status": status,
            "message": message,
            "started_at": self.started_at.isoformat(timespec="seconds"),
            "ended_at": ended.isoformat(timespec="seconds"),
            "duration_seconds": round((ended - self.started_at).total_seconds(), 3),
            "errors": self.errors,
            "skipped_rows": self.skipped,
        }
        if error_time:
            summary["error_time"] = error_time
        if failure_loop_context:
            summary["failure_loop_context"] = failure_loop_context
        self.summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.event("run_finished", **summary)
        for handler in list(self._log.handlers):
            handler.close()
            self._log.removeHandler(handler)


class WorkflowExecutor:
    def __init__(
        self,
        project_dir: Path,
        project: dict[str, Any],
        callback: EventCallback | None = None,
        backend: Any | None = None,
        clipboard: Any | None = None,
        collaboration: Any | None = None,
    ) -> None:
        self.project_dir = Path(project_dir)
        self.project = project
        self.callback = callback or (lambda _event, _data: None)
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.pause_event.set()
        self.pause_requested = threading.Event()
        self._backend = backend
        self._custom_backend = backend is not None
        self._clipboard = clipboard
        self.collaboration = collaboration
        self.collaboration_fingerprint = ""
        self.single_step = False
        self.logger: RunLogger | None = None
        self._was_paused = False
        self._pause_message = "流程已暂停"
        self._excel_frames: list[dict[str, Any]] = []
        self._failure_loop_context: list[dict[str, Any]] = []
        self._current_step: dict[str, Any] | None = None
        self._current_context: dict[str, Any] = {}

    @property
    def backend(self) -> Any:
        if self._backend is None:
            import pyautogui

            pyautogui.FAILSAFE = True
            pyautogui.PAUSE = 0.05
            self._backend = pyautogui
        return self._backend

    @property
    def clipboard(self) -> Any:
        if self._clipboard is None:
            import pyperclip

            self._clipboard = pyperclip
        return self._clipboard

    def emit(self, event: str, **data: Any) -> None:
        self.callback(event, data)

    def request_stop(self) -> None:
        self.stop_event.set()
        self.pause_event.set()

    def pause(self) -> None:
        self.pause_requested.clear()
        self.pause_event.clear()

    def request_pause(self) -> None:
        self.pause_requested.set()

    def resume(self) -> None:
        self.pause_requested.clear()
        self.pause_event.set()

    def _outside_schedule(self) -> bool:
        settings = self.project.get("settings", {})
        windows = settings.get("schedule_windows")
        return bool(settings.get("schedule_enabled") and windows and not active_schedule_window(datetime.now(), windows))

    def _pause_at_safe_boundary(self) -> None:
        if self._outside_schedule():
            self.emit("schedule_pause")
            while self._outside_schedule():
                if self.stop_event.wait(0.25):
                    raise WorkflowStopped("用户停止了流程")
            self.emit("schedule_resume")
        if not self.pause_requested.is_set():
            return
        self._pause_message = "已暂停，下一行尚未开始"
        self.pause_event.clear()
        if not self.pause_requested.is_set():
            self.pause_event.set()
        self.pause_requested.clear()
        self.checkpoint()
        self._pause_message = "流程已暂停"

    def checkpoint(self) -> None:
        if self.stop_event.is_set():
            raise WorkflowStopped("用户停止了流程")
        while not self.pause_event.is_set():
            if not self._was_paused:
                self._was_paused = True
                self.emit("status", status="paused", message=self._pause_message)
            if self.stop_event.is_set():
                raise WorkflowStopped("用户停止了流程")
            self.pause_event.wait(0.1)
        if self.stop_event.is_set():
            raise WorkflowStopped("用户停止了流程")
        if self._was_paused:
            self._was_paused = False
            self.emit("status", status="running", message="流程继续运行")

    def interruptible_sleep(self, seconds: float) -> None:
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            self.checkpoint()
            time.sleep(min(0.1, max(0.0, end - time.monotonic())))

    def run(self) -> RunResult:
        errors = validate_project(self.project, self.project_dir)
        if errors:
            raise ValueError("运行前检查失败：\n" + "\n".join(f"• {item}" for item in errors))
        self.logger = RunLogger(
            self.project_dir,
            self.project.get("name", "未命名流程"),
            self.project.get("settings", {}),
        )
        self.logger.event("run_started", project=self.project.get("name"))
        status, message = "completed", "流程执行完成"
        failure_exception = ""
        error_screenshot_path = ""
        try:
            self._pause_at_safe_boundary()
            self.checkpoint()
            if not self._custom_backend:
                platform_support.desktop_check()
            self._activate_target_window()
            countdown = int(self.project.get("settings", {}).get("countdown", 3) or 0)
            for remain in range(countdown, 0, -1):
                self.emit("countdown", seconds=remain)
                self.interruptible_sleep(1)
            context = self._base_context()
            self._execute_steps(self.project.get("steps", []), context, top_level=True)
        except WorkflowStopped as exc:
            status, message = "stopped", str(exc)
        except SkipIteration as exc:
            status, message = "failed", f"“跳过当前行”只能在 Excel 循环内使用：{exc.reason}"
            failure_exception = type(exc).__name__
        except StopLoop:
            status, message = "failed", "“结束循环”只能在 Excel 循环内使用"
            failure_exception = StopLoop.__name__
        except Exception as exc:
            status, message = "failed", str(exc)
            failure_exception = type(exc).__name__
            if not isinstance(exc, StepFailed):
                self.logger.errors += 1
        finally:
            error_time = ""
            if status == "failed":
                failed_at = datetime.now()
                error_time = failed_at.isoformat(timespec="milliseconds")
                self.logger.event(
                    "run_error",
                    message=message,
                    exception=failure_exception,
                    error_time=error_time,
                    failure_loop_context=self._failure_loop_context,
                )
                screenshot = self._capture_error(self._current_step, self._current_context, failed_at)
                error_screenshot_path = str(screenshot) if screenshot else ""
            self.logger.finish(status, message, error_time, self._failure_loop_context)
        result = RunResult(
            status=status,
            message=message,
            run_dir=self.logger.run_dir,
            errors=self.logger.errors,
            skipped=self.logger.skipped,
            error_time=error_time,
            error_screenshot_path=error_screenshot_path,
            failure_loop_context=list(self._failure_loop_context),
        )
        self.emit(
            "finished",
            status=result.status,
            message=result.message,
            run_dir=str(result.run_dir),
            errors=result.errors,
            skipped=result.skipped,
            error_time=result.error_time,
            error_screenshot_path=result.error_screenshot_path,
            failure_loop_context=result.failure_loop_context,
        )
        return result

    def _base_context(self) -> dict[str, Any]:
        now = datetime.now()
        return {
            "日期": now.strftime("%Y-%m-%d"),
            "时间": now.strftime("%H%M%S"),
        }

    def _execute_steps(
        self, steps: list[dict[str, Any]], context: dict[str, Any], *, top_level: bool = False
    ) -> None:
        if top_level:
            total = sum(1 for step in steps if step.get("enabled", True))
            processed = 0
            self.emit("progress", unit="步骤", processed=0, total=total)
        for index, step in enumerate(steps, start=1):
            if not self._excel_frames:
                self._pause_at_safe_boundary()
            self.checkpoint()
            if not step.get("enabled", True):
                assert self.logger
                self.logger.event(
                    "step_skipped", step_id=step.get("id"), step=step.get("name"), reason="步骤已禁用"
                )
                self.emit("step", step_id=step.get("id"), state="disabled", message="已禁用")
                continue
            self.emit(
                "step",
                step_id=step.get("id"),
                state="running",
                message=step.get("name", "未命名步骤"),
                index=index,
            )
            self._current_step = step
            self._current_context = context
            self._execute_with_policy(step, context)
            if top_level:
                processed += 1
                # 最后一个循环保留实际行数，尤其是其他电脑仍在执行的协同批次。
                if step["type"] != "loop" or processed < total:
                    self.emit("progress", unit="步骤", processed=processed, total=total)

    def _execute_with_policy(self, step: dict[str, Any], context: dict[str, Any]) -> None:
        assert self.logger
        retries = max(0, int(step.get("retries", 0) or 0))
        attempts = retries + 1
        started = time.monotonic()
        self.logger.event("step_started", step_id=step.get("id"), step=step.get("name"))
        for attempt in range(1, attempts + 1):
            self._failure_loop_context = []
            try:
                self.interruptible_sleep(float(step.get("before_wait", 0) or 0))
                if not self._excel_frames:
                    self._pause_at_safe_boundary()
                self.checkpoint()
                self._guard_target_window(step)
                self._execute_step(step, context)
                self.interruptible_sleep(float(step.get("after_wait", 0) or 0))
                duration = round(time.monotonic() - started, 3)
                self.logger.event(
                    "step_succeeded",
                    step_id=step.get("id"),
                    step=step.get("name"),
                    duration_seconds=duration,
                    attempt=attempt,
                )
                self.emit("step", step_id=step.get("id"), state="success", message="完成")
                return
            except (WorkflowStopped, SkipIteration, StopLoop):
                raise
            except Exception as exc:
                if attempt < attempts:
                    self.logger.event(
                        "step_retry",
                        step_id=step.get("id"),
                        step=step.get("name"),
                        attempt=attempt,
                        message=str(exc),
                    )
                    self.emit(
                        "step", step_id=step.get("id"), state="retry", message=f"重试 {attempt}/{retries}"
                    )
                    self.interruptible_sleep(0.5)
                    continue
                message = str(exc)
                if not isinstance(exc, StepFailed):
                    self.logger.error(step, message)
                self.emit("step", step_id=step.get("id"), state="error", message=message)
                policy = step.get("on_error", "stop")
                if policy == "skip_step":
                    self._failure_loop_context = []
                    self.logger.event(
                        "step_skipped", step_id=step.get("id"), step=step.get("name"), reason=message
                    )
                    return
                if policy == "skip_iteration":
                    self._failure_loop_context = []
                    raise SkipIteration(message, step.get("name", ""))
                if policy == "stop_loop":
                    self._failure_loop_context = []
                    raise StopLoop()
                self._remember_failed_row()
                raise StepFailed(f"步骤“{step.get('name')}”失败：{message}") from exc

    def _remember_failed_row(self) -> None:
        if not self._failure_loop_context:
            self._failure_loop_context = [
                {
                    "name": str(frame.get("name", "Excel 循环")),
                    "mode": str(frame.get("mode", "excel")),
                    "sequence": frame.get("sequence", ""),
                    "row": frame.get("row", ""),
                }
                for frame in self._excel_frames
            ]

    def _execute_step(self, step: dict[str, Any], context: dict[str, Any]) -> None:
        stype = step["type"]
        if stype == "launch_app":
            self._launch_application(step, context)
            return
        if stype == "note":
            return
        if stype == "breakpoint":
            assert self.logger
            self.pause()
            self.logger.event(
                "breakpoint_reached", step_id=step.get("id"), step=step.get("name")
            )
            self.emit(
                "breakpoint",
                step_id=step.get("id"),
                message=step.get("name", "断点"),
            )
            self.checkpoint()
            return
        if stype == "wait":
            self.interruptible_sleep(float(step.get("seconds", 0) or 0))
            return
        if stype == "click":
            self._click(step)
            return
        if stype == "text":
            self._type_text(step, context)
            return
        if stype == "hotkey":
            keys = parse_hotkey(render_variables(step.get("keys", ""), context))
            if not keys:
                raise ValueError("快捷键不能为空")
            self.backend.hotkey(*keys)
            return
        if stype == "screenshot":
            self._screenshot(step, context)
            return
        if stype == "image_wait":
            self._wait_image(step)
            return
        if stype == "image_check":
            found = self._locate(step) is not None
            assert self.logger
            self.logger.event(
                "image_checked", step_id=step.get("id"), step=step.get("name"), found=found
            )
            branch = step.get("found_steps", []) if found else step.get("missing_steps", [])
            self._execute_steps(branch, context)
            return
        if stype == "loop":
            if step.get("source_mode", "excel") == "collaboration":
                self._collaboration_loop(step, context)
            else:
                self._excel_loop(step, context)
            return
        if stype == "excel_write":
            self._excel_write(step, context)
            return
        if stype == "ocr":
            self._ocr(step, context)
            return
        raise ValueError(f"不支持的步骤类型：{stype}")

    def _launch_application(self, step: dict[str, Any], context: dict[str, Any]) -> None:
        app_path, args, working_dir = platform_support.launch_settings(step)
        application = resolve_project_path(
            self.project_dir, render_variables(app_path, context)
        )
        if not application.exists():
            raise FileNotFoundError(f"应用程序不存在：{application}")
        working_value = render_variables(working_dir, context).strip()
        working_directory = resolve_project_path(self.project_dir, working_value) if working_value else application.parent
        if not working_directory.is_dir():
            raise NotADirectoryError(f"工作目录不存在：{working_directory}")
        arguments = render_variables(args, context).strip()
        platform_support.launch_native(application, arguments, working_directory)
        if self.logger:
            self.logger.event(
                "application_launched",
                step=step.get("name"),
                application=str(application),
                arguments=arguments,
                working_directory=str(working_directory),
            )

    def _click(self, step: dict[str, Any]) -> None:
        if step.get("target_mode") == "image":
            box = self._locate(step)
            if box is None:
                raise LookupError("指定图片未出现在屏幕范围内")
            point = self.backend.center(box)
            x = int(point.x if hasattr(point, "x") else point[0]) + int(step.get("offset_x", 0) or 0)
            y = int(point.y if hasattr(point, "y") else point[1]) + int(step.get("offset_y", 0) or 0)
        else:
            x, y = int(step.get("x", 0)), int(step.get("y", 0))
        global_region = self.project.get("screen", {}).get("region")
        if not point_in_region(x, y, global_region):
            raise RuntimeError(f"点击坐标 X={x}，Y={y} 超出全局屏幕范围")
        self.backend.click(
            x=x,
            y=y,
            clicks=max(1, min(3, int(step.get("clicks", 1) or 1))),
            interval=max(0.0, float(step.get("interval", 0.12) or 0)),
            button=step.get("button", "left"),
        )

    def _type_text(self, step: dict[str, Any], context: dict[str, Any]) -> None:
        text = render_variables(step.get("text", ""), context)
        restore = self.project.get("settings", {}).get("restore_clipboard", True)
        old_value: str | None = None
        try:
            if restore:
                try:
                    old_value = self.clipboard.paste()
                except Exception:
                    old_value = None
            modifier = "command" if sys.platform == "darwin" else "ctrl"
            if step.get("clear_first"):
                self.backend.hotkey(modifier, "a")
                self.backend.press("backspace")
            self.clipboard.copy(text)
            self.backend.hotkey(modifier, "v")
            if step.get("press_enter"):
                self.backend.press("enter")
        finally:
            if restore and old_value is not None:
                try:
                    self.clipboard.copy(old_value)
                except Exception:
                    pass

    def _screenshot(self, step: dict[str, Any], context: dict[str, Any]) -> Path:
        assert self.logger
        region = parse_region(step.get("region")) if step.get("capture_mode") == "region" else None
        region = self._effective_region(region)
        raw_name = render_variables(step.get("filename", "截图_{{时间}}.png"), context)
        name = safe_filename(raw_name)
        if not name.lower().endswith(".png"):
            name += ".png"
        base = self.logger.screenshot_dir / name
        target = base
        counter = 2
        while target.exists():
            target = base.with_name(f"{base.stem}_{counter}{base.suffix}")
            counter += 1
        image, _origin = self._grab_screen(region)
        image.save(target)
        self.logger.event("screenshot_saved", step=step.get("name"), path=str(target))
        return target

    def _locate(self, step: dict[str, Any]) -> Any | None:
        from PIL import Image, UnidentifiedImageError

        images = [resolve_project_path(self.project_dir, value) for value in template_paths(step)]
        if not images:
            raise FileNotFoundError("尚未选择模板图片")
        kwargs: dict[str, Any] = {
            "confidence": float(step.get("confidence", 0.85) or 0.85),
        }
        region = self._effective_region(step.get("region"))
        haystack: Any | None = None
        origin = (0, 0)
        if not self._custom_backend and hasattr(self.backend, "locate"):
            haystack, origin = self._grab_screen(region)
        available = haystack.size if haystack is not None else (region[2:] if region else None)
        oversized = 0
        for image in images:
            if not image.exists():
                raise FileNotFoundError(f"模板图片不存在：{image}")
            try:
                # OpenCV's imread() cannot reliably open Unicode paths on Windows.
                with Image.open(image) as opened:
                    if available and (opened.width > available[0] or opened.height > available[1]):
                        oversized += 1
                        continue
                    needle = opened.convert("RGB")
                if haystack is not None:
                    box = self.backend.locate(needle, haystack, **kwargs)
                    if box is not None:
                        return ScreenBox(
                            int(box.left) + origin[0],
                            int(box.top) + origin[1],
                            int(box.width),
                            int(box.height),
                        )
                else:
                    call_kwargs = dict(kwargs)
                    if region:
                        call_kwargs["region"] = region
                    box = self.backend.locateOnScreen(needle, **call_kwargs)
                    if box is not None:
                        return box
            except UnidentifiedImageError as exc:
                raise RuntimeError(f"模板图片格式无效或文件已损坏：{image}") from exc
            except Exception as exc:
                if exc.__class__.__name__ == "ImageNotFoundException":
                    continue
                if "confidence" in str(exc).lower() or "opencv" in str(exc).lower():
                    raise RuntimeError("带相似度的图片识别需要安装 opencv-python") from exc
                raise
        if oversized == len(images):
            raise ValueError(f"所有模板均超过有效识别范围（{available[0]} × {available[1]}），请扩大范围或重新截取模板")
        return None

    def _grab_screen(self, region: tuple[int, int, int, int] | None = None) -> tuple[Any, tuple[int, int]]:
        if self._custom_backend:
            return self.backend.screenshot(region=region), (region[0], region[1]) if region else (0, 0)
        from PIL import ImageGrab

        if sys.platform == "darwin" and not region:
            # Pillow 的全屏截图使用 Retina 像素，而鼠标事件使用逻辑坐标。
            region = platform_support.mac_desktop_bounds()
        if region:
            x, y, width, height = region
            return ImageGrab.grab(bbox=(x, y, x + width, y + height), all_screens=True), (x, y)
        if sys.platform == "win32":
            origin = (
                int(ctypes.windll.user32.GetSystemMetrics(76)),
                int(ctypes.windll.user32.GetSystemMetrics(77)),
            )
        else:
            origin = (0, 0)
        return ImageGrab.grab(all_screens=True), origin

    def _effective_region(self, step_region: Any = None) -> tuple[int, int, int, int] | None:
        return intersect_regions(step_region, self.project.get("screen", {}).get("region"))

    def _wait_image(self, step: dict[str, Any]) -> None:
        timeout = max(0.0, float(step.get("timeout", 15) or 0))
        interval = max(0.1, float(step.get("interval", 0.5) or 0.5))
        expect_found = step.get("condition", "appear") == "appear"
        deadline = time.monotonic() + timeout
        while True:
            self.checkpoint()
            found = self._locate(step) is not None
            if found == expect_found:
                return
            if time.monotonic() >= deadline:
                condition = "出现" if expect_found else "消失"
                raise TimeoutError(f"等待图片{condition}超时（{timeout:g} 秒）")
            self.interruptible_sleep(min(interval, max(0.0, deadline - time.monotonic())))

    def _excel_loop(self, step: dict[str, Any], parent_context: dict[str, Any]) -> None:
        from openpyxl import load_workbook

        assert self.logger
        excel_path = resolve_project_path(self.project_dir, str(step.get("excel_file", ""))).resolve()
        # 同一文件的嵌套循环共享工作簿，只由最外层保存，避免互相覆盖。
        owner = next((frame for frame in self._excel_frames if frame.get("path") == excel_path), None)
        if owner is not None:
            workbook = owner["sheet"].parent
        else:
            has_write_step = any(
                child.get("type") == "excel_write"
                for child in iter_steps(step.get("children", []), enabled_only=True)
            )
            workbook = load_workbook(excel_path, read_only=not has_write_step, data_only=not has_write_step)
        workbook_changed = False
        all_rows_processed = False
        try:
            sheet_name = str(step.get("sheet", "")).strip()
            if sheet_name and sheet_name not in workbook.sheetnames:
                raise ValueError(f"工作表不存在：{sheet_name}")
            sheet = workbook[sheet_name] if sheet_name else workbook.active
            header_row = max(1, int(step.get("header_row", 1) or 1))
            headers = excel_headers(sheet, header_row)
            header_map = {name: index for index, name in enumerate(headers, 1) if name}
            for active in self._excel_frames:
                if active.get("sheet") is sheet and active["header_row"] == header_row:
                    header_map = active["header_map"]
                    break
            selected = [str(item).strip() for item in step.get("columns", []) if str(item).strip()]
            if selected:
                missing = [name for name in selected if name not in header_map]
                if missing:
                    raise ValueError("Excel 中不存在列：" + "、".join(missing))
            else:
                selected = list(header_map)
            start_row = max(header_row + 1, int(step.get("start_row", header_row + 1) or header_row + 1))
            configured_end = int(step.get("end_row", 0) or 0)
            end_row = min(sheet.max_row, configured_end) if configured_end > 0 else sheet.max_row
            total = max(0, end_row - start_row + 1)
            outermost_loop = not self._excel_frames
            if outermost_loop:
                self.emit("progress", unit="行", processed=0, total=total)
            rows = sheet.iter_rows(min_row=start_row, max_row=end_row, max_col=len(headers), values_only=True)
            empty_row = (None,) * len(headers)
            for sequence, row_number in enumerate(range(start_row, end_row + 1), start=1):
                if outermost_loop:
                    self._pause_at_safe_boundary()
                self.checkpoint()
                row_context = dict(parent_context)
                values = next(rows, empty_row)
                for name, column_index in header_map.items():
                    value = values[column_index - 1] if column_index <= len(values) else sheet.cell(row_number, column_index).value
                    row_context[name] = self._excel_value(value)
                row_context["循环.行号"] = row_number
                row_context["循环.序号"] = sequence
                self.emit(
                    "iteration",
                    row=row_number,
                    index=sequence,
                    total=total,
                    values={key: row_context.get(key, "") for key in selected},
                )
                if step.get("skip_empty", True) and all(row_context.get(name, "") in ("", None) for name in selected):
                    self.logger.skipped_row(row_context, "所选列均为空", step.get("name", "Excel 循环"))
                    if outermost_loop and sequence < total:
                        self.emit("progress", unit="行", processed=sequence, total=total)
                    continue
                frame = {
                    "name": step.get("name", "Excel 循环"),
                    "mode": "excel",
                    "path": excel_path,
                    "sequence": sequence,
                    "sheet": sheet,
                    "header_row": header_row,
                    "header_map": header_map,
                    "row": row_number,
                    "changed": False,
                }
                self._excel_frames.append(frame)
                try:
                    try:
                        self._execute_steps(step.get("children", []), row_context)
                    except SkipIteration as exc:
                        self.logger.skipped_row(row_context, exc.reason, exc.step_name)
                    except StopLoop:
                        self.logger.event("loop_stopped", step=step.get("name"), row=row_number)
                        break
                finally:
                    self._excel_frames.pop()
                    if frame["changed"]:
                        workbook_changed = True
                if outermost_loop and sequence < total:
                    self.emit("progress", unit="行", processed=sequence, total=total)
            else:
                all_rows_processed = True
        finally:
            if owner is not None:
                if workbook_changed:
                    owner["changed"] = True
            else:
                try:
                    if workbook_changed:
                        save_workbook(workbook, excel_path)
                except PermissionError as exc:
                    raise PermissionError(f"无法写入 Excel，请先关闭正在占用该文件的程序：{excel_path}") from exc
                finally:
                    workbook.close()
        # 提前结束循环或工作簿保存失败时，不把剩余行标记为已处理。
        if outermost_loop and total and all_rows_processed:
            self.emit("progress", unit="行", processed=total, total=total)

    def _collaboration_loop(self, step: dict[str, Any], parent_context: dict[str, Any]) -> None:
        if not self.collaboration:
            raise CollaborationError("尚未连接主电脑，请先在协同管理中完成配置")
        assert self.logger
        batch_id = str(step.get("batch_id", "")).strip()
        required = str(step.get("required_result_column", "")).strip()
        fingerprint = self.collaboration_fingerprint or workflow_fingerprint(self.project)
        statistics = self.collaboration.stats(batch_id)
        total = sum(statistics.values())
        sequence = 0
        outermost_loop = not self._excel_frames

        def report_batch(counts: dict[str, int]) -> None:
            self.emit(
                "progress", unit="批次", processed=counts.get("completed", 0) + counts.get("skipped", 0),
                total=sum(counts.values()),
            )

        def refresh_batch() -> None:
            try:
                counts = self.collaboration.stats(batch_id)
            except CollaborationError:
                # 进度查询失败时保留最后一次确认的数量，不触发整批重试。
                return
            report_batch(counts)

        if outermost_loop:
            report_batch(statistics)
            next_refresh = time.monotonic() + 3
        while True:
            if outermost_loop:
                if sequence and (self.pause_requested.is_set() or self._outside_schedule()):
                    statistics = self.collaboration.stats(batch_id)
                    report_batch(statistics)
                    if not statistics.get("pending"):
                        break
                self._pause_at_safe_boundary()
            self.checkpoint()
            task = self.collaboration.claim(batch_id, fingerprint)
            if not task:
                break
            sequence += 1
            row_context = dict(parent_context)
            row_context.update(task.get("payload", {}))
            row_context["循环.行号"] = task.get("source_row", "")
            row_context["循环.序号"] = sequence
            self.emit(
                "iteration",
                row=task.get("source_row", ""),
                collaborative=True,
                index=sequence,
                total=total,
                values=task.get("payload", {}),
            )
            frame = {
                "name": step.get("name", "Excel 循环"),
                "mode": "collaboration",
                "sequence": sequence,
                "task_id": task["id"],
                "claim_token": task["claim_token"],
                "row": task.get("source_row", ""),
                "result": {},
            }
            heartbeat_stop = threading.Event()

            def heartbeat(task=task, heartbeat_stop=heartbeat_stop) -> None:
                while not heartbeat_stop.wait(30):
                    try:
                        self.collaboration.heartbeat(task["id"], task["claim_token"])
                    except Exception as exc:
                        self.logger.event("collaboration_heartbeat_failed", task_id=task["id"], message=str(exc))

            heartbeat_thread = threading.Thread(target=heartbeat, daemon=True)
            heartbeat_thread.start()
            self._excel_frames.append(frame)
            stop_loop = False
            try:
                try:
                    self._execute_steps(step.get("children", []), row_context)
                    # 只检查本次实际写入的值，不接受原始数据中已有的结果。
                    if required and not frame["result"].get(required, "").strip():
                        raise RuntimeError(f"第 {frame['row']} 行未写入必填结果列“{required}”或内容为空")
                except SkipIteration as exc:
                    self.collaboration.finish(task["id"], task["claim_token"], "skipped", frame["result"], exc.reason)
                    self.logger.skipped_row(row_context, exc.reason, exc.step_name)
                except StopLoop:
                    self.collaboration.finish(
                        task["id"], task["claim_token"], "skipped", frame["result"], "流程结束当前循环"
                    )
                    stop_loop = True
                except WorkflowStopped:
                    self.collaboration.finish(
                        task["id"], task["claim_token"], "review", frame["result"], "执行电脑停止，需人工确认"
                    )
                    raise
                except Exception as exc:
                    self._remember_failed_row()
                    self.collaboration.finish(task["id"], task["claim_token"], "failed", frame["result"], str(exc))
                    raise
                else:
                    self.collaboration.finish(task["id"], task["claim_token"], "completed", frame["result"])
            finally:
                self._excel_frames.pop()
                heartbeat_stop.set()
                heartbeat_thread.join(timeout=1)
            if stop_loop or self.single_step:
                break
            if outermost_loop and time.monotonic() >= next_refresh:
                refresh_batch()
                next_refresh = time.monotonic() + 3
        if outermost_loop:
            refresh_batch()

    def _excel_write(self, step: dict[str, Any], context: dict[str, Any]) -> None:
        if not self._excel_frames:
            raise RuntimeError("Excel 写入只能在 Excel 循环内部执行")
        column = render_variables(step.get("column", ""), context).strip()
        if not column:
            raise ValueError("写入列不能为空")
        value = render_variables(step.get("value", ""), context)
        frame = self._excel_frames[-1]
        if frame.get("mode") == "collaboration":
            frame["result"][column] = value
            context[column] = value
            if self.logger:
                self.logger.event(
                    "database_value_written",
                    step=step.get("name"),
                    task_id=frame["task_id"],
                    column=column,
                    value=value,
                )
            return
        sheet = frame["sheet"]
        header_map = frame["header_map"]
        if column not in header_map:
            column_index = sheet.max_column + 1
            sheet.cell(frame["header_row"], column_index).value = column
            header_map[column] = column_index
        sheet.cell(frame["row"], header_map[column]).value = value
        context[column] = value
        frame["changed"] = True
        if self.logger:
            self.logger.event(
                "excel_value_written",
                step=step.get("name"),
                row=frame["row"],
                column=column,
                value=value,
            )

    def _ocr(self, step: dict[str, Any], context: dict[str, Any]) -> None:
        region = self._effective_region(step.get("region"))
        image, _origin = self._grab_screen(region)
        variable = str(step.get("variable_name", "OCR结果")).strip() or "OCR结果"
        original = bool(step.get("ocr_original_scale"))
        result = _recognize(image, original) or []
        text = "\n".join(str(line[1]) for line in result)
        expected = render_variables(step.get("contains_text", ""), {**context, variable: text}).strip()
        if not original and min(image.size) < 736 and (
            not result or any(line[2] < 0.85 for line in result) or (expected and expected not in text)
        ):
            self.checkpoint()
            retry = _recognize(image, True)
            if retry:
                text = "\n".join(str(line[1]) for line in retry)
                expected = render_variables(step.get("contains_text", ""), {**context, variable: text}).strip()
        context[variable] = text
        if expected and expected not in text:
            raise LookupError(f"OCR 结果中未找到文字：{expected}")
        if self.logger:
            self.logger.event("ocr_completed", variable=variable, character_count=len(text))

    @staticmethod
    def _excel_value(value: Any) -> Any:
        if value is None:
            return ""
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(value, date):
            return value.strftime("%Y-%m-%d")
        return value

    def _guard_target_window(self, step: dict[str, Any]) -> None:
        expected = str(self.project.get("settings", {}).get("target_window_title", "")).strip()
        if not expected or step.get("type") in {"launch_app", "wait", "note"}:
            return
        getter = getattr(self.backend, "getActiveWindowTitle", None)
        if sys.platform != "win32" and not self._custom_backend:
            getter = platform_support.active_title
        if not getter:
            return
        actual = str(getter() or "")
        if expected.lower() not in actual.lower():
            raise RuntimeError(f"当前窗口不是目标窗口：期望包含“{expected}”，实际为“{actual}”")

    def _activate_target_window(self) -> None:
        expected = str(self.project.get("settings", {}).get("target_window_title", "")).strip()
        if not expected:
            return
        first_action = next(
            (
                step
                for step in self.project.get("steps", [])
                if step.get("enabled", True) and step.get("type") not in {"wait", "note"}
            ),
            None,
        )
        if first_action and first_action.get("type") == "launch_app":
            return
        if sys.platform != "win32" and not self._custom_backend:
            platform_support.activate_window(expected)
            return
        getter = getattr(self.backend, "getWindowsWithTitle", None)
        if not getter:
            return
        windows = getter(expected)
        if not windows:
            raise RuntimeError(f"未找到标题包含“{expected}”的目标窗口")
        window = windows[0]
        try:
            if getattr(window, "isMinimized", False):
                window.restore()
            window.activate()
        except Exception as exc:
            raise RuntimeError(f"无法激活目标窗口“{expected}”：{exc}") from exc

    def _foreground_window_region(self) -> tuple[int, int, int, int] | None:
        if sys.platform != "win32":
            return None
        try:
            handle = ctypes.windll.user32.GetForegroundWindow()
            rectangle = wintypes.RECT()
            if not handle or not ctypes.windll.user32.GetWindowRect(handle, ctypes.byref(rectangle)):
                return None
            width = rectangle.right - rectangle.left
            height = rectangle.bottom - rectangle.top
            if width <= 0 or height <= 0:
                return None
            return rectangle.left, rectangle.top, width, height
        except (AttributeError, OSError):
            return None

    def _capture_error(
        self,
        step: dict[str, Any] | None,
        context: dict[str, Any],
        failed_at: datetime,
    ) -> Path | None:
        if not self.project.get("settings", {}).get("auto_error_screenshot", True):
            return None
        assert self.logger
        try:
            directory = self.project_dir / "错误截图"
            directory.mkdir(parents=True, exist_ok=True)
            step_name = str((step or {}).get("name", "流程启动"))
            timestamp = failed_at.strftime("%Y%m%d_%H%M%S_%f")[:-3]
            target = directory / safe_filename(f"报错_{timestamp}_{step_name}.png")
            foreground = self._foreground_window_region()
            try:
                region = self._effective_region(foreground)
            except ValueError:
                region = self._effective_region()
            image, _origin = self._grab_screen(region)
            image.save(target)
            self.logger.event(
                "error_screenshot_saved",
                step=step_name,
                path=str(target),
                error_time=failed_at.isoformat(timespec="milliseconds"),
            )
            return target
        except Exception as exc:
            self.logger.event(
                "error_screenshot_failed", step=(step or {}).get("name", "流程启动"), message=str(exc)
            )
            return None
