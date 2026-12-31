from __future__ import annotations

import json
import math
import re
import shutil
import sys
import tempfile
import uuid
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from platform_support import launch_settings


APP_NAME = "桌面流程工坊"
APP_VERSION = "3.0.27"
PROJECT_FILE = "project.json"
STEP_TYPES = {
    "launch_app": "打开应用",
    "click": "鼠标点击",
    "text": "输入文本",
    "hotkey": "快捷键",
    "wait": "固定等待",
    "screenshot": "截图保存",
    "image_check": "判断图片",
    "image_wait": "等待图片",
    "loop": "Excel 循环",
    "excel_write": "Excel 写入",
    "ocr": "OCR 文字识别",
    "breakpoint": "断点",
    "note": "注释",
}
ERROR_POLICIES = {
    "stop": "停止流程",
    "skip_step": "跳过步骤",
    "skip_iteration": "跳过当前行",
    "stop_loop": "结束循环",
}


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def default_step(step_type: str) -> dict[str, Any]:
    if step_type not in STEP_TYPES:
        raise ValueError(f"未知步骤类型：{step_type}")
    step: dict[str, Any] = {
        "id": new_id(),
        "type": step_type,
        "name": STEP_TYPES[step_type],
        "enabled": True,
        "before_wait": 0.0,
        "after_wait": 0.0,
        "retries": 0,
        "on_error": "stop",
    }
    if step_type == "click":
        step["before_wait"] = 0.5
    elif step_type == "loop":
        step["before_wait"] = 0.2
    defaults: dict[str, dict[str, Any]] = {
        "launch_app": {"application_path": "", "arguments": "", "working_directory": ""},
        "click": {
            "target_mode": "fixed",
            "x": 0,
            "y": 0,
            "image": "",
            "images": [],
            "region": None,
            "clicks": 1,
            "button": "left",
            "interval": 0.12,
            "confidence": 0.85,
            "offset_x": 0,
            "offset_y": 0,
        },
        "text": {"text": "", "clear_first": False, "press_enter": False},
        "hotkey": {"keys": "ctrl+s"},
        "wait": {"seconds": 1.0},
        "screenshot": {
            "capture_mode": "full",
            "region": None,
            "filename": "截图_{{时间}}.png",
        },
        "image_check": {
            "image": "",
            "images": [],
            "region": None,
            "confidence": 0.85,
            "found_steps": [],
            "missing_steps": [],
        },
        "image_wait": {
            "image": "",
            "images": [],
            "condition": "appear",
            "region": None,
            "confidence": 0.85,
            "timeout": 15.0,
            "interval": 0.5,
        },
        "loop": {
            "source_mode": "excel",
            "excel_file": "",
            "sheet": "",
            "header_row": 1,
            "start_row": 2,
            "end_row": 0,
            "columns": [],
            "skip_empty": True,
            "batch_id": "",
            "children": [],
        },
        "excel_write": {"column": "", "value": ""},
        "ocr": {
            "region": None,
            "language": "ch_sim_en",
            "variable_name": "OCR结果",
            "contains_text": "",
        },
        "breakpoint": {},
        "note": {"content": ""},
    }
    step.update(defaults[step_type])
    return step


def new_project(name: str = "未命名流程") -> dict[str, Any]:
    now = datetime.now().isoformat(timespec="seconds")
    return {
        "id": uuid.uuid4().hex,
        "version": 3,
        "name": name,
        "created_at": now,
        "updated_at": now,
        "screen": {},
        "settings": {
            "countdown": 3,
            "auto_error_screenshot": True,
            "restore_clipboard": True,
            "target_window_title": "",
            "sensitive_columns": [],
            "mask_keep_last": 4,
            "schedule_enabled": False,
            "schedule_time": "09:00",
            "schedule_windows": [],
        },
        "steps": [],
    }


def active_schedule_window(now: datetime, windows: Iterable[dict[str, str]]) -> str:
    for index, window in enumerate(windows):
        try:
            start_time = datetime.strptime(str(window["start"]), "%H:%M").time()
            end_time = datetime.strptime(str(window["end"]), "%H:%M").time()
        except (KeyError, TypeError, ValueError):
            continue
        if start_time == end_time:
            continue
        start = datetime.combine(now.date(), start_time)
        end = datetime.combine(now.date(), end_time)
        if end < start:
            if now < end:
                start -= timedelta(days=1)
            else:
                end += timedelta(days=1)
        if start <= now < end:
            return f"{start:%Y-%m-%d}#{index}"
    return ""


def format_duration(seconds: float) -> str:
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


class TaskEstimate:
    """按当前进度单位的平均处理速度估算，计时使用单调时钟。"""

    def __init__(self) -> None:
        self.unit = ""
        self.total = self.processed = self.baseline = 0
        self.started = self.updated = 0.0
        self.run_started: float | None = None
        self.paused_at: float | None = None

    def update(self, unit: str, processed: int, total: int, tick: float) -> None:
        if self.run_started is None:
            self.run_started = tick
        if unit != self.unit or total != self.total or processed < self.processed or processed == 0:
            # 接入已有协同批次时，之前完成的记录不能计入本次测速。
            self.unit, self.total = unit, total
            self.baseline = processed
            self.started = tick
        self.processed = processed
        self.updated = tick

    def pause(self, tick: float) -> None:
        if self.paused_at is None:
            self.paused_at = tick

    def resume(self, tick: float) -> None:
        if self.paused_at is None:
            return
        pause_duration = tick - self.paused_at
        if self.run_started is not None:
            self.run_started += pause_duration
        if self.unit == "批次":
            # 暂停期间其他电脑仍可能处理任务，以下一次批次统计为新起点。
            self.unit = ""
        else:
            self.started += pause_duration
            self.updated += pause_duration
        self.paused_at = None

    def elapsed_seconds(self, tick: float) -> float:
        if self.run_started is None:
            return 0.0
        end = self.paused_at if self.paused_at is not None else tick
        return max(0.0, end - self.run_started)

    def remaining_seconds(self, tick: float, *, freeze_paused: bool = False) -> float | None:
        if self.paused_at is not None:
            if not freeze_paused:
                return None
            tick = self.paused_at
        count = self.processed - self.baseline
        if not self.unit or count <= 0 or self.processed >= self.total:
            return None
        average = (self.updated - self.started) / count
        seconds = average * (self.total - self.processed) - (tick - self.updated)
        return seconds if seconds > 0 else None


def estimated_finish(now: datetime, seconds: float, windows: Iterable[dict[str, str]]) -> datetime | None:
    """把剩余执行时间换算为本地时间，跨午夜的时段拆分后与重叠时段合并。"""
    intervals = []
    for window in windows:
        start, end = (datetime.strptime(window[key], "%H:%M").time() for key in ("start", "end"))
        left, right = start.hour * 3600 + start.minute * 60, end.hour * 3600 + end.minute * 60
        if left < right:
            intervals.append((left, right))
        elif left > right:
            intervals.extend([(left, 86400), (0, right)])
    merged: list[tuple[int, int]] = []
    for left, right in sorted(intervals):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        elif left < right:
            merged.append((left, right))
    if not merged:
        try:
            return now + timedelta(seconds=seconds)
        except OverflowError:
            return None
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    daily = sum(end - start for start, end in merged)
    try:
        # 先用掉今天剩余时段，再跳过完整工作日，只需遍历首尾两天。
        for _ in range(2):
            for start, end in merged:
                begin = max(now, day + timedelta(seconds=start))
                available = (day + timedelta(seconds=end) - begin).total_seconds()
                if available > 0:
                    if seconds <= available:
                        return begin + timedelta(seconds=seconds)
                    seconds -= available
            skip = max(0, math.ceil(seconds / daily) - 1)
            day += timedelta(days=1 + skip)
            seconds -= daily * skip
    except OverflowError:
        return None
    return None


def iter_steps(steps: Iterable[dict[str, Any]], *, enabled_only: bool = False) -> Iterable[dict[str, Any]]:
    for step in steps:
        if enabled_only and not step.get("enabled", True):
            continue
        yield step
        if step.get("type") == "loop":
            yield from iter_steps(step.get("children", []), enabled_only=enabled_only)
        elif step.get("type") == "image_check":
            yield from iter_steps(step.get("found_steps", []), enabled_only=enabled_only)
            yield from iter_steps(step.get("missing_steps", []), enabled_only=enabled_only)


def excel_headers(sheet: Any, header_row: int) -> list[str]:
    headers = [str(cell.value).strip() if cell.value is not None else "" for cell in sheet[header_row]]
    if not any(headers):
        raise ValueError("Excel 表头为空")
    duplicates = sorted(name for name, count in Counter(headers).items() if name and count > 1)
    if duplicates:
        raise ValueError("Excel 存在重复列名：" + "、".join(duplicates))
    return headers


def save_workbook(workbook: Any, target: Path) -> None:
    # 在同一目录写完再替换，避免保存中断时截断原工作簿。
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=target.suffix, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        workbook.save(temporary)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def validate_project(project: dict[str, Any], project_dir: Path | None = None) -> list[str]:
    errors: list[str] = []
    seen: set[str] = set()
    inside_loop_ids: set[str] = set()
    global_region: tuple[int, int, int, int] | None = None
    screen = project.get("screen", {})
    if not isinstance(screen, dict):
        errors.append("全局屏幕范围配置格式无效")
    elif screen.get("region") not in (None, "", []):
        try:
            global_region = parse_region(screen.get("region"))
        except (TypeError, ValueError) as exc:
            errors.append(f"全局屏幕范围：{exc}")

    def collect_loop_children(steps: Iterable[dict[str, Any]], inside_loop: bool = False) -> None:
        for item in steps:
            if inside_loop:
                inside_loop_ids.add(str(item.get("id", "")))
            if item.get("type") == "loop":
                collect_loop_children(item.get("children", []), True)
            elif item.get("type") == "image_check":
                collect_loop_children(item.get("found_steps", []), inside_loop)
                collect_loop_children(item.get("missing_steps", []), inside_loop)

    def can_write_result(steps: list[dict[str, Any]], column: str) -> bool:
        for item in steps:
            if not item.get("enabled", True):
                continue
            if item.get("type") == "excel_write":
                target = str(item.get("column", "")).strip()
                if target == column or "{{" in target:
                    return True
            # 内层本地循环写入它自己的表格，不能作为外层协同任务的结果。
            if item.get("type") == "image_check" and any(
                can_write_result(item.get(branch, []), column) for branch in ("found_steps", "missing_steps")
            ):
                return True
        return False

    def validate_collaboration_nesting(
        steps: Iterable[dict[str, Any]], inside_collaboration: bool = False
    ) -> None:
        for item in steps:
            if not item.get("enabled", True):
                continue
            if item.get("type") == "loop":
                collaborative = item.get("source_mode") == "collaboration"
                if collaborative and inside_collaboration:
                    errors.append(f"{item.get('name', 'Excel 循环')}：协同任务循环不能互相嵌套")
                validate_collaboration_nesting(
                    item.get("children", []), inside_collaboration or collaborative
                )
            elif item.get("type") == "image_check":
                validate_collaboration_nesting(item.get("found_steps", []), inside_collaboration)
                validate_collaboration_nesting(item.get("missing_steps", []), inside_collaboration)

    collect_loop_children(project.get("steps", []))
    validate_collaboration_nesting(project.get("steps", []))
    settings = project.get("settings", {})
    windows = settings.get("schedule_windows", [])
    if settings.get("schedule_enabled") and windows:
        if not isinstance(windows, list):
            errors.append("运行时段配置格式无效")
        else:
            for index, window in enumerate(windows, start=1):
                try:
                    start = str(window["start"])
                    end = str(window["end"])
                    if not re.fullmatch(r"\d{2}:\d{2}", start) or not re.fullmatch(r"\d{2}:\d{2}", end):
                        raise ValueError
                    start_time = datetime.strptime(start, "%H:%M").time()
                    end_time = datetime.strptime(end, "%H:%M").time()
                    if start_time == end_time:
                        errors.append(f"运行时段 {index}：开始时间和结束时间不能相同")
                except (KeyError, TypeError, ValueError):
                    errors.append(f"运行时段 {index}：时间格式应为 HH:mm")
    if not str(project.get("name", "")).strip():
        errors.append("项目名称不能为空")
    if not project.get("steps"):
        errors.append("流程至少需要一个步骤")
    for step in iter_steps(project.get("steps", [])):
        sid = str(step.get("id", ""))
        if not sid or sid in seen:
            errors.append(f"步骤 ID 缺失或重复：{step.get('name', '未命名步骤')}")
        seen.add(sid)
    for step in iter_steps(project.get("steps", []), enabled_only=True):
        sid = str(step.get("id", ""))
        stype = step.get("type")
        name = step.get("name", STEP_TYPES.get(stype, "未知步骤"))
        if stype not in STEP_TYPES:
            errors.append(f"{name}：未知步骤类型 {stype}")
            continue
        if global_region is not None:
            if stype == "click" and step.get("target_mode", "fixed") == "fixed":
                if not point_in_region(int(step.get("x", 0)), int(step.get("y", 0)), global_region):
                    errors.append(f"{name}：固定坐标超出全局屏幕范围")
            elif stype in {"click", "image_check", "image_wait", "screenshot", "ocr"}:
                step_region = step.get("region")
                if stype == "screenshot" and step.get("capture_mode") != "region":
                    step_region = None
                try:
                    intersect_regions(step_region, global_region)
                except (TypeError, ValueError) as exc:
                    errors.append(f"{name}：{exc}")
        if stype == "launch_app":
            application, _, working_directory = launch_settings(step)
            application, working_directory = application.strip(), working_directory.strip()
            if not application:
                errors.append(f"{name}：尚未选择应用程序")
            elif project_dir and "{{" not in application and not resolve_project_path(project_dir, application).exists():
                errors.append(f"{name}：应用程序不存在：{application}")
            if working_directory and project_dir and "{{" not in working_directory and not resolve_project_path(project_dir, working_directory).is_dir():
                errors.append(f"{name}：工作目录不存在：{working_directory}")
        if stype == "excel_write":
            if sid not in inside_loop_ids:
                errors.append(f"{name}：只能放在 Excel 循环内部")
            if not str(step.get("column", "")).strip():
                errors.append(f"{name}：写入列不能为空")
        if stype in {"click", "image_check", "image_wait"}:
            uses_image = stype != "click" or step.get("target_mode") == "image"
            if uses_image:
                images = template_paths(step)
                if not images:
                    errors.append(f"{name}：尚未选择模板图片")
                elif project_dir:
                    for image in images:
                        path = resolve_project_path(project_dir, image)
                        if not path.exists():
                            errors.append(f"{name}：模板图片不存在：{image}")
                            continue
                        try:
                            from PIL import Image

                            with Image.open(path) as opened:
                                opened.verify()
                        except Exception:
                            errors.append(f"{name}：模板图片无效或已损坏：{image}")
        if step.get("region") not in (None, "", []):
            try:
                parse_region(step.get("region"))
            except (TypeError, ValueError) as exc:
                errors.append(f"{name}：{exc}")
        if stype == "loop":
            source_mode = str(step.get("source_mode", "excel"))
            if source_mode == "collaboration":
                if not str(step.get("batch_id", "")).strip():
                    errors.append(f"{name}：尚未选择协同任务批次")
                required = str(step.get("required_result_column", "")).strip()
                if required and not can_write_result(step.get("children", []), required):
                    errors.append(f"{name}：缺少用于必填结果列“{required}”的 Excel 写入步骤")
            else:
                excel_file = str(step.get("excel_file", "")).strip()
                if not excel_file:
                    errors.append(f"{name}：尚未选择 Excel 文件")
                elif project_dir and not resolve_project_path(project_dir, excel_file).exists():
                    errors.append(f"{name}：Excel 文件不存在：{excel_file}")
                elif project_dir:
                    try:
                        from openpyxl import load_workbook

                        path = resolve_project_path(project_dir, excel_file)
                        with closing(load_workbook(path, read_only=True, data_only=True)) as workbook:
                            sheet_name = str(step.get("sheet", "")).strip()
                            if sheet_name and sheet_name not in workbook.sheetnames:
                                raise ValueError(f"工作表不存在：{sheet_name}")
                            sheet = workbook[sheet_name] if sheet_name else workbook.active
                            header_row = max(1, int(step.get("header_row", 1) or 1))
                            headers = set(excel_headers(sheet, header_row))
                            missing = [column for column in step.get("columns", []) if column not in headers]
                            if missing:
                                errors.append(f"{name}：Excel 中不存在列：{'、'.join(missing)}")
                    except Exception as exc:
                        errors.append(f"{name}：无法读取 Excel：{exc}")
        if stype == "ocr" and not str(step.get("variable_name", "")).strip():
            errors.append(f"{name}：结果变量名不能为空")
        if stype == "hotkey" and not parse_hotkey(str(step.get("keys", ""))):
            errors.append(f"{name}：快捷键不能为空")
        for field in ("before_wait", "after_wait"):
            if float(step.get(field, 0) or 0) < 0:
                errors.append(f"{name}：等待时间不能小于 0")
    return errors


def template_paths(step: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    primary = str(step.get("image", "")).strip()
    if primary:
        paths.append(primary)
    for value in step.get("images", []):
        value = str(value).strip()
        if value and value not in paths:
            paths.append(value)
    return paths


def migrate_project(project: dict[str, Any]) -> dict[str, Any]:
    defaults = new_project(str(project.get("name", "未命名流程")))
    project.setdefault("version", 1)
    project.setdefault("id", uuid.uuid4().hex)
    project.setdefault("screen", {})
    settings = project.setdefault("settings", {})
    for key, value in defaults["settings"].items():
        settings.setdefault(key, value)

    def migrate_steps(steps: list[dict[str, Any]]) -> None:
        for step in steps:
            stype = step.get("type")
            if stype not in STEP_TYPES:
                continue
            merged = default_step(stype)
            merged.update(step)
            step.clear()
            step.update(merged)
            if stype == "loop":
                step.pop("write_column", None)
                step.pop("write_value", None)
                migrate_steps(step.setdefault("children", []))
            elif stype == "image_check":
                migrate_steps(step.setdefault("found_steps", []))
                migrate_steps(step.setdefault("missing_steps", []))

    migrate_steps(project.setdefault("steps", []))
    project["version"] = 3
    return project


def resolve_project_path(project_dir: Path, value: str | Path) -> Path:
    path = Path(str(value).replace("\\", "/")) if sys.platform != "win32" else Path(value)
    return path if path.is_absolute() else project_dir / path


def project_relative_path(project_dir: Path, path: str | Path) -> str:
    candidate = Path(path).resolve()
    try:
        return candidate.relative_to(project_dir.resolve()).as_posix()
    except ValueError:
        return str(candidate)


def save_project(project_dir: Path, project: dict[str, Any]) -> Path:
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "assets" / "templates").mkdir(parents=True, exist_ok=True)
    (project_dir / "runs").mkdir(exist_ok=True)
    backup_dir = project_dir / "backups"
    backup_dir.mkdir(exist_ok=True)
    target = project_dir / PROJECT_FILE
    if target.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        shutil.copy2(target, backup_dir / f"project_{stamp}.json")
        backups = sorted(backup_dir.glob("project_*.json"), reverse=True)
        for old in backups[5:]:
            old.unlink(missing_ok=True)
    project["updated_at"] = datetime.now().isoformat(timespec="seconds")
    payload = json.dumps(project, ensure_ascii=False, indent=2)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=project_dir, delete=False, suffix=".tmp"
    ) as handle:
        handle.write(payload)
        temporary = Path(handle.name)
    temporary.replace(target)
    return target


def load_project(project_dir: Path) -> dict[str, Any]:
    target = project_dir / PROJECT_FILE
    with target.open("r", encoding="utf-8") as handle:
        project = json.load(handle)
    if not isinstance(project.get("steps"), list):
        raise ValueError("项目文件中的 steps 必须是列表")
    return migrate_project(project)


_VARIABLE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


def render_variables(value: Any, context: dict[str, Any]) -> str:
    text = "" if value is None else str(value)

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        return str(context.get(key, match.group(0)))

    return _VARIABLE.sub(replace, text)


def parse_hotkey(value: str) -> list[str]:
    aliases = {
        "control": "ctrl",
        "return": "enter",
        "windows": "win",
        "command": "command" if sys.platform == "darwin" else "win",
        "cmd": "command" if sys.platform == "darwin" else "win",
    }
    return [aliases.get(part.strip().lower(), part.strip().lower()) for part in value.split("+") if part.strip()]


def parse_region(value: Any) -> tuple[int, int, int, int] | None:
    if value in (None, "", []):
        return None
    if isinstance(value, str):
        parts = [part.strip() for part in value.replace("，", ",").split(",")]
    else:
        parts = list(value)
    if len(parts) != 4:
        raise ValueError("屏幕范围应为 x,y,宽度,高度")
    region = tuple(int(float(part)) for part in parts)
    if region[2] <= 0 or region[3] <= 0:
        raise ValueError("屏幕范围的宽度和高度必须大于 0")
    return region


def intersect_regions(first: Any, second: Any) -> tuple[int, int, int, int] | None:
    first_region = parse_region(first)
    second_region = parse_region(second)
    if first_region is None:
        return second_region
    if second_region is None:
        return first_region
    left = max(first_region[0], second_region[0])
    top = max(first_region[1], second_region[1])
    right = min(first_region[0] + first_region[2], second_region[0] + second_region[2])
    bottom = min(first_region[1] + first_region[3], second_region[1] + second_region[3])
    if right <= left or bottom <= top:
        raise ValueError("步骤屏幕范围与全局屏幕范围没有重叠区域")
    return left, top, right - left, bottom - top


def point_in_region(x: int, y: int, region: Any) -> bool:
    parsed = parse_region(region)
    if parsed is None:
        return True
    left, top, width, height = parsed
    return left <= x < left + width and top <= y < top + height


def safe_filename(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    return cleaned or "截图.png"
