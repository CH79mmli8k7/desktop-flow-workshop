from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from datetime import datetime
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from openpyxl import Workbook, load_workbook
from PIL import Image, ImageDraw, ImageFont

import core
from core import (
    default_step,
    load_project,
    new_project,
    parse_hotkey,
    parse_region,
    render_variables,
    save_project,
    validate_project,
)
from executor import WorkflowExecutor


class FakeImage:
    size = (40, 30)

    def save(self, path: Path) -> None:
        Path(path).write_bytes(b"fake-png")


class FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.images: dict[str, bool] = {}
        self.last_needle: object | None = None

    def hotkey(self, *keys: str) -> None:
        self.calls.append(("hotkey", *keys))

    def press(self, key: str) -> None:
        self.calls.append(("press", key))

    def click(self, **kwargs: object) -> None:
        self.calls.append(("click", kwargs))

    def screenshot(self, region: object = None) -> FakeImage:
        self.calls.append(("screenshot", region))
        return FakeImage()

    def locateOnScreen(self, image: object, **_kwargs: object) -> object | None:
        self.last_needle = image
        return None

    def center(self, _box: object) -> object:
        return SimpleNamespace(x=6, y=7)

    def getActiveWindowTitle(self) -> str:
        return "测试窗口"


class BlockingBackend(FakeBackend):
    def __init__(self, fail_on: str = "") -> None:
        super().__init__()
        self.first_call = threading.Event()
        self.release = threading.Event()
        self.fail_on = fail_on

    def hotkey(self, *keys: str) -> None:
        self.calls.append(("hotkey", *keys))
        if len(self.calls) == 1:
            self.first_call.set()
            self.release.wait(2)
        if keys == (self.fail_on,):
            raise RuntimeError("模拟执行失败")


class FakeClipboard:
    def __init__(self) -> None:
        self.value = "原内容"

    def copy(self, value: str) -> None:
        self.value = value

    def paste(self) -> str:
        return self.value


class CoreTests(unittest.TestCase):
    def test_elapsed_uses_whole_run_across_units_and_multiple_pauses(self) -> None:
        estimate = core.TaskEstimate()
        estimate.pause(0)
        estimate.resume(10)
        self.assertEqual(estimate.elapsed_seconds(15), 0)
        estimate.update("步骤", 0, 4, 16)
        estimate.update("行", 0, 5, 21)
        estimate.update("行", 1, 5, 31)
        estimate.pause(35)
        estimate.pause(37)
        self.assertEqual(estimate.elapsed_seconds(99), 19)
        self.assertEqual(estimate.remaining_seconds(99, freeze_paused=True), 36)
        estimate.resume(105)
        self.assertEqual(estimate.elapsed_seconds(106), 20)
        estimate.update("批次", 4, 12, 110)
        estimate.pause(125)
        estimate.resume(205)
        self.assertEqual(estimate.elapsed_seconds(208), 42)
        self.assertEqual(core.format_duration(90061.8), "25:01:01")

    def test_ocr_retry_reuses_only_current_screenshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            backend = FakeBackend()
            executor = WorkflowExecutor(Path(temp), new_project(), backend=backend)
            step = dict(default_step("ocr"), contains_text="已确认")
            for first in ([], [[None, "未确认", 0.98]], [[None, "已确认", 0.48]]):
                with patch("executor._recognize", side_effect=[first, [[None, "已确认123", 0.99]]]) as call:
                    context = {}
                    executor._ocr(step, context)
                    self.assertEqual(context["OCR结果"], "已确认123")
                    self.assertEqual([args.args[1] for args in call.call_args_list], [False, True])
                    self.assertIs(call.call_args_list[0].args[0], call.call_args_list[1].args[0])
            self.assertEqual(backend.calls.count(("screenshot", None)), 3)
            step["ocr_original_scale"] = True
            with patch("executor._recognize", return_value=[[None, "不匹配", 0.9]]) as call:
                with self.assertRaises(LookupError):
                    executor._ocr(step, {})
                self.assertTrue(call.call_args.args[1])
                self.assertEqual(call.call_count, 1)

    def test_fast_ocr_model_reused_without_reusing_text(self) -> None:
        from executor import _load_ocr
        _load_ocr.cache_clear()
        self.addCleanup(_load_ocr.cache_clear)
        with tempfile.TemporaryDirectory() as temp, patch("rapidocr_onnxruntime.RapidOCR") as model:
            model.return_value.side_effect = [([[None, "甲", 0.97]], 0), ([[None, "乙", 0.98]], 0)]
            context = {}
            for expected in ["甲", "乙"]:
                executor = WorkflowExecutor(Path(temp), new_project(), backend=FakeBackend())
                executor._ocr(default_step("ocr"), context)
                self.assertEqual(context["OCR结果"], expected)
            model.assert_called_once()
            self.assertEqual(model.return_value.call_count, 2)

    def test_estimate_excludes_pause_and_restarts_on_unit_or_batch_change(self) -> None:
        estimate = core.TaskEstimate()
        estimate.update("步骤", 0, 4, 0)
        self.assertIsNone(estimate.remaining_seconds(1))
        estimate.update("步骤", 1, 4, 5)
        self.assertEqual(estimate.remaining_seconds(7), 13)
        estimate.pause(7)
        estimate.pause(8)
        self.assertIsNone(estimate.remaining_seconds(50))
        estimate.resume(107)
        self.assertEqual(estimate.remaining_seconds(107), 13)
        estimate.update("步骤", 2, 4, 110)
        self.assertEqual(estimate.remaining_seconds(110), 10)
        estimate.update("行", 0, 5, 120)
        self.assertIsNone(estimate.remaining_seconds(120))
        estimate.update("行", 1, 5, 122)
        self.assertEqual(estimate.remaining_seconds(122), 8)
        self.assertIsNone(estimate.remaining_seconds(131))
        estimate.update("行", 5, 5, 132)
        self.assertIsNone(estimate.remaining_seconds(132))
        estimate.update("批次", 80, 100, 150)
        self.assertIsNone(estimate.remaining_seconds(150))
        estimate.update("批次", 84, 100, 160)
        self.assertEqual(estimate.remaining_seconds(160), 40)
        estimate.pause(161)
        estimate.resume(321)
        estimate.update("批次", 95, 100, 322)
        self.assertIsNone(estimate.remaining_seconds(322))
        estimate.update("批次", 96, 100, 325)
        self.assertEqual(estimate.remaining_seconds(325), 12)

    def test_finish_time_handles_breaks_overnight_and_overlapping_windows(self) -> None:
        periods = [{"start": "09:00", "end": "12:00"}, {"start": "11:00", "end": "12:30"},
                   {"start": "14:00", "end": "17:00"}]
        now = datetime(2026, 12, 31, 11, 30)
        self.assertEqual(core.estimated_finish(now, 3600, periods), datetime(2026, 12, 31, 12, 30))
        self.assertEqual(core.estimated_finish(now, 5400, periods), datetime(2026, 12, 31, 14, 30))
        self.assertEqual(core.estimated_finish(now, 4 * 3600 + 1, periods), datetime(2027, 1, 1, 9, 0, 1))
        self.assertEqual(core.estimated_finish(now, 17 * 3600, periods), datetime(2027, 1, 2, 17))
        self.assertEqual(core.estimated_finish(now, 17 * 3600 + .5, periods), datetime(2027, 1, 3, 9, 0, 0, 500000))
        night = [{"start": "22:00", "end": "02:00"}]
        now = datetime(2026, 12, 31, 23, 30)
        self.assertEqual(core.estimated_finish(now, 3600, night), datetime(2027, 1, 1, 0, 30))
        self.assertEqual(core.estimated_finish(now, 10800, night), datetime(2027, 1, 1, 22, 30))
        self.assertEqual(core.estimated_finish(now, 10800, []), datetime(2027, 1, 1, 2, 30))

    def test_task_progress_counts_enabled_steps_and_keeps_stopped_position(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project = new_project()
            project["settings"]["countdown"] = 0
            project["steps"] = [dict(default_step("wait"), seconds=0) for _ in range(3)]
            project["steps"][1]["enabled"] = False
            progress = []

            def receive(event, data):
                if event == "progress":
                    progress.append((data["unit"], data["processed"], data["total"]))
                    if data["processed"] == 1:
                        executor.request_stop()

            executor = WorkflowExecutor(Path(temp), project, callback=receive, backend=FakeBackend())
            self.assertEqual(executor.run().status, "stopped")
            self.assertEqual(progress, [("步骤", 0, 2), ("步骤", 1, 2)])

    def test_excel_progress_waits_for_workbook_save(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            book = Workbook()
            book.active.append(["名称"])
            book.active.append(["测试"])
            book.save(directory / "输入.xlsx")
            project = new_project()
            project["settings"].update(countdown=0, auto_error_screenshot=False)
            write = dict(default_step("excel_write"), column="结果", value="已处理")
            project["steps"] = [dict(default_step("loop"), excel_file="输入.xlsx", children=[write])]
            events = []
            with patch("executor.save_workbook", side_effect=PermissionError("文件占用")) as save:
                result = WorkflowExecutor(directory, project, lambda e, d: events.append((e, d)), backend=FakeBackend()).run()
            save.assert_called_once()
            self.assertEqual(result.status, "failed")
            self.assertEqual([d["processed"] for e, d in events if e == "progress" and d["unit"] == "行"], [0])

    def test_interrupted_excel_save_keeps_original(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "原始.xlsx"
            target.write_bytes(b"original")
            book = Workbook()
            def interrupted(path):
                path.write_bytes(b"partial")
                raise OSError("模拟写入中断")
            with patch.object(book, "save", interrupted), self.assertRaises(OSError):
                core.save_workbook(book, target)
            self.assertEqual(target.read_bytes(), b"original")
            self.assertEqual(list(root.iterdir()), [target])

    def test_schedule_waits_before_window_activation_and_rechecks_before_second_row(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book = Workbook()
            for value in ["姓名", "甲", "乙"]:
                book.active.append([value])
            book.save(root / "名单.xlsx")
            project = new_project()
            project["settings"].update(countdown=0, schedule_enabled=True,
                                       schedule_windows=[{"start": "09:00", "end": "10:00"}])
            project["steps"] = [dict(default_step("loop"), excel_file="名单.xlsx", before_wait=0,
                                     children=[default_step("hotkey"), default_step("hotkey")])]
            backend = FakeBackend()
            def stop_when_waiting(event, data):
                if event == "schedule_pause":
                    executor.request_stop()
            executor = WorkflowExecutor(root, project, callback=stop_when_waiting, backend=backend)
            with patch("executor.active_schedule_window", return_value=""), patch.object(executor, "_activate_target_window") as activate:
                self.assertEqual(executor.run().status, "stopped")
                activate.assert_not_called()
            executor = WorkflowExecutor(root, project, callback=stop_when_waiting, backend=backend)
            with patch("executor.active_schedule_window", side_effect=lambda *_: not backend.calls):
                self.assertEqual(executor.run().status, "stopped")
            self.assertEqual(len(backend.calls), 2)

    def test_nested_writes_to_same_workbook_survive_outer_save(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book = Workbook()
            for sheet in (book.active, book.create_sheet("明细")):
                sheet.append(["编号"])
                sheet.append(["001"])
            book.save(root / "数据.xlsx")
            outer = dict(default_step("loop"), excel_file="数据.xlsx", before_wait=0)
            inner = dict(default_step("loop"), excel_file="数据.xlsx", sheet="明细", before_wait=0)
            inner["children"] = [dict(default_step("excel_write"), column="结果", value="内层")]
            outer["children"] = [inner, dict(default_step("excel_write"), column="结果", value="外层")]
            project = new_project()
            project["settings"]["countdown"] = 0
            project["steps"] = [outer]
            result = WorkflowExecutor(root, project, backend=FakeBackend()).run()
            self.assertEqual(result.status, "completed")
            checked = load_workbook(root / "数据.xlsx")
            self.assertEqual(checked.active["B2"].value, "外层")
            self.assertEqual(checked["明细"]["B2"].value, "内层")
            checked.close()

    def test_disabled_branch_and_ambiguous_excel_headers(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book = Workbook()
            book.active.append(["姓名", " 姓名 "])
            book.save(root / "名单.xlsx")
            project = new_project()
            loop = dict(default_step("loop"), excel_file="名单.xlsx")
            project["steps"] = [loop]
            self.assertIn("重复列名", str(validate_project(project, root)))
            loop.update(enabled=False, children=[default_step("image_check")])
            self.assertEqual(validate_project(project, root), [])

    def test_large_template_does_not_block_matching_smaller_alternative(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            Image.new("RGB", (90, 30)).save(root / "大.png")
            Image.new("RGB", (10, 10)).save(root / "小.png")
            step = dict(default_step("image_check"), image="大.png", region=[5, 10, 50, 50])
            executor = WorkflowExecutor(root, new_project(), backend=FakeBackend())
            with self.assertRaisesRegex(ValueError, "模板.*范围"):
                executor._locate(step)
            step["images"] = ["小.png"]
            with patch.object(executor.backend, "locateOnScreen", return_value="matched") as locate:
                self.assertEqual(executor._locate(step), "matched")
                self.assertEqual(locate.call_args.args[0].size, (10, 10))

    def test_repeated_screenshots_keep_short_unique_names(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project = new_project()
            project["settings"]["countdown"] = 0
            project["steps"] = [dict(default_step("screenshot"), filename="记录.png") for _ in range(3)]
            result = WorkflowExecutor(Path(temp), project, backend=FakeBackend()).run()
            self.assertEqual({p.name for p in (result.run_dir / "screenshots").iterdir()},
                             {"记录.png", "记录_2.png", "记录_3.png"})

    def test_global_screen_region_intersection_and_points(self) -> None:
        self.assertIsNone(core.intersect_regions(None, None))
        self.assertEqual(core.intersect_regions(None, [10, 20, 300, 200]), (10, 20, 300, 200))
        self.assertEqual(
            core.intersect_regions([0, 0, 100, 100], [50, 25, 100, 100]),
            (50, 25, 50, 75),
        )
        self.assertEqual(
            core.intersect_regions([-200, -100, 300, 200], [-50, -150, 100, 200]),
            (-50, -100, 100, 150),
        )
        with self.assertRaisesRegex(ValueError, "步骤屏幕范围与全局屏幕范围没有重叠区域"):
            core.intersect_regions([0, 0, 10, 10], [10, 0, 10, 10])
        self.assertTrue(core.point_in_region(-50, -100, [-50, -100, 100, 150]))
        self.assertTrue(core.point_in_region(49, 49, [-50, -100, 100, 150]))
        self.assertFalse(core.point_in_region(50, 49, [-50, -100, 100, 150]))
        self.assertFalse(core.point_in_region(49, 50, [-50, -100, 100, 150]))

    def test_global_region_rejects_outside_fixed_click_and_disjoint_step_region(self) -> None:
        project = new_project("全局范围校验")
        project["steps"] = [default_step("wait")]
        project["screen"]["region"] = [0, 0, 0, 100]
        self.assertTrue(any("全局屏幕范围" in error for error in validate_project(project)))

        click = default_step("click")
        click.update({"x": 100, "y": 20, "target_mode": "fixed"})
        project["screen"]["region"] = [0, 0, 100, 100]
        project["steps"] = [click]
        self.assertTrue(any("固定坐标超出全局屏幕范围" in error for error in validate_project(project)))

        screenshot = default_step("screenshot")
        screenshot.update({"capture_mode": "region", "region": [200, 0, 10, 10]})
        project["steps"] = [screenshot]
        self.assertTrue(any("没有重叠区域" in error for error in validate_project(project)))

        click.update({"x": -50, "y": -50})
        screenshot["region"] = [-150, -150, 100, 100]
        project["screen"]["region"] = [-100, -100, 200, 200]
        project["steps"] = [click, screenshot]
        self.assertFalse(any("屏幕范围" in error or "固定坐标" in error for error in validate_project(project)))

    def test_schedule_windows_match_normal_cross_midnight_and_overlap(self) -> None:
        periods = [
            {"start": "08:30", "end": "12:00"},
            {"start": "14:00", "end": "18:00"},
        ]
        self.assertEqual(core.active_schedule_window(datetime(2026, 11, 8, 8, 30), periods), "2026-11-08#0")
        self.assertEqual(core.active_schedule_window(datetime(2026, 11, 8, 13, 0), periods), "")
        self.assertEqual(
            core.active_schedule_window(
                datetime(2026, 11, 9, 1, 0), [{"start": "22:00", "end": "02:00"}]
            ),
            "2026-11-08#0",
        )
        self.assertTrue(
            core.active_schedule_window(
                datetime(2026, 11, 8, 10, 0),
                [{"start": "08:00", "end": "10:00"}, {"start": "10:00", "end": "12:00"}],
            )
        )
        self.assertTrue(
            core.active_schedule_window(
                datetime(2026, 11, 8, 10, 30),
                [{"start": "08:00", "end": "11:00"}, {"start": "10:00", "end": "12:00"}],
            )
        )

    def test_invalid_schedule_windows_are_rejected(self) -> None:
        project = new_project("时段校验")
        project["steps"] = [default_step("wait")]
        self.assertEqual(project["settings"]["schedule_windows"], [])
        project["settings"]["schedule_enabled"] = True
        project["settings"]["schedule_windows"] = [
            {"start": "25:00", "end": "26:00"},
            {"start": "09:00", "end": "09:00"},
        ]

        errors = validate_project(project)

        self.assertTrue(any("运行时段" in error for error in errors))

    def test_variables_hotkey_and_region(self) -> None:
        self.assertEqual(render_variables("你好{{姓名}}-{{未知}}", {"姓名": "小王"}), "你好小王-{{未知}}")
        self.assertEqual(parse_hotkey("Control + Shift + S"), ["ctrl", "shift", "s"])
        self.assertEqual(parse_region("1,2,300,400"), (1, 2, 300, 400))
        self.assertEqual(default_step("click")["before_wait"], 0.5)
        self.assertEqual(default_step("loop")["before_wait"], 0.2)

    def test_project_round_trip_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            project = new_project("测试")
            project["steps"] = [default_step("wait")]
            save_project(directory, project)
            loaded = load_project(directory)
            self.assertEqual(loaded["name"], "测试")
            self.assertEqual(validate_project(loaded, directory), [])
            json.loads((directory / "project.json").read_text(encoding="utf-8"))

    def test_legacy_loop_write_fields_are_removed_on_load(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            loop = default_step("loop")
            loop.update({"write_column": "旧状态", "write_value": "旧内容"})
            project = new_project("旧循环回写")
            project["steps"] = [loop]
            save_project(directory, project)

            loaded_loop = load_project(directory)["steps"][0]

            self.assertNotIn("write_column", loaded_loop)
            self.assertNotIn("write_value", loaded_loop)

    def test_launch_application_supports_variables_and_skips_initial_window_activation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            application = directory / "测试程序.exe"
            application.write_bytes(b"")
            project = new_project("启动应用测试")
            project["settings"].update({"countdown": 0, "target_window_title": "尚未启动的窗口"})
            step = default_step("launch_app")
            step.update(
                {
                    "application_path": application.name,
                    "arguments": "--user {{姓名}}",
                    "working_directory": ".",
                }
            )
            project["steps"] = [step]
            executor = WorkflowExecutor(directory, project, backend=FakeBackend())
            executor._base_context = lambda: {"姓名": "小王"}

            with patch.object(os, "startfile") as startfile:
                result = executor.run()

            self.assertEqual(result.status, "completed")
            startfile.assert_called_once_with(str(application), "open", "--user 小王", str(directory))

    def test_launch_application_allows_blank_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            application = directory / "微信.exe"
            application.write_bytes(b"")
            step = default_step("launch_app")
            step["application_path"] = application.name
            executor = WorkflowExecutor(directory, new_project(), backend=FakeBackend())

            with patch.object(os, "startfile") as startfile:
                executor._launch_application(step, {})

            startfile.assert_called_once_with(str(application), "open", cwd=str(directory))

    def test_breakpoint_pauses_until_user_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            reached = threading.Event()
            events: list[tuple[str, dict[str, object]]] = []
            results = []

            def callback(event: str, data: dict[str, object]) -> None:
                events.append((event, data))
                if event == "breakpoint":
                    reached.set()

            breakpoint = default_step("breakpoint")
            hotkey = default_step("hotkey")
            hotkey["keys"] = "enter"
            project = new_project("断点测试")
            project["settings"]["countdown"] = 0
            project["steps"] = [breakpoint, hotkey]
            backend = FakeBackend()
            executor = WorkflowExecutor(Path(temp), project, callback=callback, backend=backend)
            worker = threading.Thread(target=lambda: results.append(executor.run()))

            worker.start()
            self.assertTrue(reached.wait(2), "流程没有到达断点")
            self.assertTrue(worker.is_alive())
            self.assertNotIn(("hotkey", "enter"), backend.calls)

            executor.resume()
            worker.join(2)

            self.assertFalse(worker.is_alive())
            self.assertEqual(results[0].status, "completed")
            self.assertIn(("hotkey", "enter"), backend.calls)
            self.assertTrue(any(event == "breakpoint" for event, _data in events))

    def test_breakpoint_can_be_stopped_without_running_next_step(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            reached = threading.Event()
            results = []
            breakpoint = default_step("breakpoint")
            hotkey = default_step("hotkey")
            hotkey["keys"] = "enter"
            project = new_project("断点停止测试")
            project["settings"]["countdown"] = 0
            project["steps"] = [breakpoint, hotkey]
            backend = FakeBackend()
            executor = WorkflowExecutor(
                Path(temp),
                project,
                callback=lambda event, _data: reached.set() if event == "breakpoint" else None,
                backend=backend,
            )
            worker = threading.Thread(target=lambda: results.append(executor.run()))

            worker.start()
            self.assertTrue(reached.wait(2), "流程没有到达断点")
            executor.request_stop()
            worker.join(2)

            self.assertFalse(worker.is_alive())
            self.assertEqual(results[0].status, "stopped")
            self.assertNotIn(("hotkey", "enter"), backend.calls)

    def test_deferred_pause_waits_for_current_excel_row_and_resumes_next_row(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            book = Workbook()
            sheet = book.active
            sheet.append(["姓名"])
            sheet.append(["甲"])
            sheet.append(["乙"])
            book.save(directory / "名单.xlsx")
            loop = default_step("loop")
            loop.update({"excel_file": "名单.xlsx", "columns": ["姓名"]})
            first = default_step("hotkey")
            first.update({"keys": "f1", "before_wait": 0, "after_wait": 0})
            second = default_step("hotkey")
            second.update({"keys": "f2", "before_wait": 0, "after_wait": 0})
            loop["children"] = [first, second]
            project = new_project("安全暂停")
            project["settings"]["countdown"] = 0
            project["steps"] = [loop]
            backend = BlockingBackend()
            paused = threading.Event()
            events: list[tuple[str, dict[str, object]]] = []

            def callback(event: str, data: dict[str, object]) -> None:
                events.append((event, data))
                if data.get("status") == "paused":
                    paused.set()

            executor = WorkflowExecutor(directory, project, callback=callback, backend=backend)
            results = []
            worker = threading.Thread(target=lambda: results.append(executor.run()))
            worker.start()
            self.assertTrue(backend.first_call.wait(2))
            executor.request_pause()
            backend.release.set()
            self.assertTrue(paused.wait(2))
            self.assertEqual(backend.calls, [("hotkey", "f1"), ("hotkey", "f2")])
            self.assertEqual([d["processed"] for e, d in events if e == "progress" and d["unit"] == "行"], [0, 1])
            self.assertTrue(worker.is_alive())

            executor.resume()
            worker.join(2)

            self.assertFalse(worker.is_alive())
            self.assertEqual(results[0].status, "completed")
            self.assertEqual(
                backend.calls,
                [("hotkey", "f1"), ("hotkey", "f2"), ("hotkey", "f1"), ("hotkey", "f2")],
            )
            self.assertTrue(
                any(data.get("message") == "已暂停，下一行尚未开始" for _event, data in events)
            )

    def test_pending_pause_can_be_cancelled_and_does_not_block_after_last_row(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            book = Workbook()
            sheet = book.active
            sheet.append(["姓名"])
            sheet.append(["甲"])
            book.save(directory / "名单.xlsx")
            loop = default_step("loop")
            loop.update({"excel_file": "名单.xlsx", "columns": ["姓名"]})
            hotkey = default_step("hotkey")
            hotkey.update({"keys": "f1", "before_wait": 0, "after_wait": 0})
            loop["children"] = [hotkey]
            project = new_project("末行暂停")
            project["settings"]["countdown"] = 0
            project["steps"] = [loop]
            backend = BlockingBackend()
            executor = WorkflowExecutor(directory, project, backend=backend)
            results = []
            worker = threading.Thread(target=lambda: results.append(executor.run()))
            worker.start()
            self.assertTrue(backend.first_call.wait(2))
            executor.request_pause()
            executor.resume()
            backend.release.set()
            worker.join(2)

            self.assertFalse(worker.is_alive())
            self.assertEqual(results[0].status, "completed")

            backend = BlockingBackend()
            executor = WorkflowExecutor(directory, project, backend=backend)
            results = []
            worker = threading.Thread(target=lambda: results.append(executor.run()))
            worker.start()
            self.assertTrue(backend.first_call.wait(2))
            executor.request_pause()
            backend.release.set()
            worker.join(2)

            self.assertFalse(worker.is_alive(), "最后一行完成后不应等待恢复")
            self.assertEqual(results[0].status, "completed")

    def test_fatal_error_saves_foreground_window_with_shared_error_time(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)

            class FailingBackend(FakeBackend):
                def hotkey(self, *keys: str) -> None:
                    raise RuntimeError("模拟停止错误")

            step = default_step("hotkey")
            step.update(
                {
                    "name": "查询按钮失败",
                    "keys": "f1",
                    "before_wait": 0,
                    "after_wait": 0,
                    "on_error": "stop",
                }
            )
            project = new_project("错误截图测试")
            project["settings"]["countdown"] = 0
            project["screen"]["region"] = [20, 30, 50, 60]
            project["steps"] = [step]
            backend = FailingBackend()
            emitted: list[tuple[str, dict[str, object]]] = []
            executor = WorkflowExecutor(
                directory,
                project,
                callback=lambda event, data: emitted.append((event, data)),
                backend=backend,
            )

            with patch.object(
                executor, "_foreground_window_region", return_value=(10, 20, 300, 200), create=True
            ):
                result = executor.run()

            self.assertEqual(result.status, "failed")
            self.assertEqual(backend.calls, [("screenshot", (20, 30, 50, 60))])
            screenshots = list((directory / "错误截图").glob("*.png"))
            self.assertEqual(len(screenshots), 1)
            self.assertRegex(
                screenshots[0].name,
                r"^报错_\d{8}_\d{6}_\d{3}_查询按钮失败\.png$",
            )
            summary = json.loads((result.run_dir / "summary.json").read_text(encoding="utf-8"))
            events = [
                json.loads(line)
                for line in (result.run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            run_error = next(event for event in events if event["event"] == "run_error")
            self.assertEqual(summary["error_time"], run_error["error_time"])
            finished = next(data for event, data in emitted if event == "finished")
            self.assertEqual(result.error_time, summary["error_time"])
            self.assertEqual(finished["error_time"], summary["error_time"])
            self.assertEqual(Path(result.error_screenshot_path), screenshots[0])
            self.assertEqual(Path(str(finished["error_screenshot_path"])), screenshots[0])

    def test_nonfatal_disabled_and_pre_step_errors_handle_screenshots_safely(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            class SelectiveBackend(FakeBackend):
                def hotkey(self, *keys: str) -> None:
                    if keys == ("f1",):
                        raise RuntimeError("允许跳过")
                    super().hotkey(*keys)

            skipped_dir = root / "跳过"
            first = default_step("hotkey")
            first.update(
                {"keys": "f1", "before_wait": 0, "after_wait": 0, "on_error": "skip_step"}
            )
            second = default_step("hotkey")
            second.update({"keys": "f2", "before_wait": 0, "after_wait": 0})
            project = new_project("跳过错误")
            project["settings"]["countdown"] = 0
            project["steps"] = [first, second]
            result = WorkflowExecutor(skipped_dir, project, backend=SelectiveBackend()).run()
            self.assertEqual(result.status, "completed")
            self.assertFalse((skipped_dir / "错误截图").exists())

            disabled_dir = root / "关闭截图"
            first["on_error"] = "stop"
            project = new_project("关闭错误截图")
            project["settings"].update({"countdown": 0, "auto_error_screenshot": False})
            project["steps"] = [first]
            result = WorkflowExecutor(disabled_dir, project, backend=SelectiveBackend()).run()
            summary = json.loads((result.run_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(result.status, "failed")
            self.assertIn("error_time", summary)
            self.assertEqual(result.error_time, summary["error_time"])
            self.assertEqual(result.error_screenshot_path, "")
            self.assertFalse((disabled_dir / "错误截图").exists())

            activation_dir = root / "激活失败"
            project = new_project("激活失败")
            project["settings"]["countdown"] = 0
            project["steps"] = [second]
            backend = FakeBackend()
            executor = WorkflowExecutor(activation_dir, project, backend=backend)
            with patch.object(executor, "_activate_target_window", side_effect=RuntimeError("无法激活")), patch.object(
                executor, "_foreground_window_region", return_value=None, create=True
            ):
                result = executor.run()
            self.assertEqual(result.status, "failed")
            self.assertEqual(backend.calls, [("screenshot", None)])

            stopped_dir = root / "用户停止"
            project = new_project("用户停止")
            project["settings"]["countdown"] = 0
            project["steps"] = [second]
            executor = WorkflowExecutor(stopped_dir, project, backend=FakeBackend())
            executor.request_stop()
            result = executor.run()
            summary = json.loads((result.run_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(result.status, "stopped")
            self.assertNotIn("error_time", summary)
            self.assertFalse((stopped_dir / "错误截图").exists())

    def test_excel_loop_records_skipped_row_and_renders_chinese(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "客户"
            sheet.append(["姓名", "手机号"])
            sheet.append(["小王", "13800000000"])
            sheet.append([None, "保留该空姓名行"])
            workbook.save(directory / "客户.xlsx")
            loop = default_step("loop")
            loop.update({"excel_file": "客户.xlsx", "sheet": "客户", "columns": ["姓名"]})
            text = default_step("text")
            text.update({"text": "你好，{{姓名}}", "before_wait": 0, "after_wait": 0})
            write = default_step("excel_write")
            write.update({"column": "处理状态", "value": "已处理-{{姓名}}"})
            loop["children"] = [text, write]
            project = new_project("测试循环")
            project["settings"]["countdown"] = 0
            project["settings"]["sensitive_columns"] = ["手机号"]
            project["steps"] = [loop]
            backend = FakeBackend()
            clipboard = FakeClipboard()
            result = WorkflowExecutor(directory, project, backend=backend, clipboard=clipboard).run()
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.skipped, 1)
            self.assertEqual(clipboard.value, "原内容")
            self.assertIn(("hotkey", "ctrl", "v"), backend.calls)
            skipped = (result.run_dir / "skipped_rows.csv").read_text(encoding="utf-8-sig")
            self.assertIn("所选列均为空", skipped)
            self.assertNotIn("保留该空姓名行", skipped)
            checked = load_workbook(directory / "客户.xlsx", data_only=True)
            self.assertEqual(checked["客户"]["C1"].value, "处理状态")
            self.assertEqual(checked["客户"]["C2"].value, "已处理-小王")
            checked.close()

    def test_standalone_excel_write_uses_current_loop_row(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["姓名"])
            sheet.append(["小王"])
            sheet.append(["小李"])
            workbook.save(directory / "名单.xlsx")
            Image.new("RGB", (8, 8), "red").save(directory / "不存在.png")
            loop = default_step("loop")
            loop.update({"excel_file": "名单.xlsx", "columns": ["姓名"]})
            write = default_step("excel_write")
            write.update({"column": "处理状态", "value": "完成-{{姓名}}"})
            check = default_step("image_check")
            check["image"] = "不存在.png"
            check["missing_steps"] = [write]
            loop["children"] = [check]
            project = new_project("独立写入")
            project["settings"]["countdown"] = 0
            project["steps"] = [loop]

            result = WorkflowExecutor(directory, project, backend=FakeBackend()).run()

            self.assertEqual(result.status, "completed")
            checked = load_workbook(directory / "名单.xlsx", data_only=True)
            self.assertEqual(checked.active["B1"].value, "处理状态")
            self.assertEqual(checked.active["B2"].value, "完成-小王")
            self.assertEqual(checked.active["B3"].value, "完成-小李")
            checked.close()

    def test_image_location_loads_unicode_path_with_pillow(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / "中文项目"
            template_dir = directory / "图片模板"
            template_dir.mkdir(parents=True)
            image_path = template_dir / "打开微信.png"
            Image.new("RGB", (12, 12), "red").save(image_path)
            step = default_step("image_check")
            step["image"] = "图片模板/打开微信.png"
            project = new_project("中文路径测试")
            backend = FakeBackend()
            result = WorkflowExecutor(directory, project, backend=backend)._locate(step)
            self.assertIsNone(result)
            self.assertIsInstance(backend.last_needle, Image.Image)

    def test_global_region_limits_recognition_screenshot_and_ocr(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            template = directory / "模板.png"
            Image.new("RGB", (8, 8), "red").save(template)

            class SpatialBackend(FakeBackend):
                def locateOnScreen(self, image: object, **kwargs: object) -> object | None:
                    self.calls.append(("locate", kwargs.get("region")))
                    return None

            project = new_project("全局范围执行")
            project["settings"]["countdown"] = 0
            project["screen"]["region"] = [10, 20, 100, 80]
            screenshot = default_step("screenshot")
            screenshot.update({"capture_mode": "full", "before_wait": 0, "after_wait": 0})
            project["steps"] = [screenshot]
            backend = SpatialBackend()
            executor = WorkflowExecutor(directory, project, backend=backend)

            result = executor.run()

            self.assertEqual(result.status, "completed")
            self.assertIn(("screenshot", (10, 20, 100, 80)), backend.calls)

            image_step = default_step("image_check")
            image_step.update({"image": "模板.png", "region": [0, 0, 50, 50]})
            executor._locate(image_step)
            self.assertIn(("locate", (10, 20, 40, 30)), backend.calls)

            ocr_step = default_step("ocr")
            ocr_step["region"] = [50, 50, 100, 100]
            with patch("executor._recognize", return_value=[[None, "测试", 1.0]]):
                executor._ocr(ocr_step, {})
            self.assertIn(("screenshot", (50, 50, 60, 50)), backend.calls)

    def test_global_region_blocks_fixed_and_image_clicks_outside_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            project = new_project("全局点击限制")
            project["screen"]["region"] = [0, 0, 100, 100]
            backend = FakeBackend()
            executor = WorkflowExecutor(directory, project, backend=backend)
            fixed = default_step("click")
            fixed.update({"x": 100, "y": 20, "target_mode": "fixed"})
            with self.assertRaisesRegex(RuntimeError, "超出全局屏幕范围"):
                executor._click(fixed)
            self.assertFalse(any(call[0] == "click" for call in backend.calls))

            template = directory / "模板.png"
            Image.new("RGB", (8, 8), "red").save(template)

            class MatchBackend(FakeBackend):
                def locateOnScreen(self, _image: object, **_kwargs: object) -> object:
                    return SimpleNamespace(left=80, top=80, width=10, height=10)

                def center(self, _box: object) -> object:
                    return SimpleNamespace(x=85, y=85)

            backend = MatchBackend()
            executor = WorkflowExecutor(directory, project, backend=backend)
            image_click = default_step("click")
            image_click.update(
                {
                    "target_mode": "image",
                    "image": "模板.png",
                    "offset_x": 20,
                    "offset_y": 0,
                }
            )
            with self.assertRaisesRegex(RuntimeError, "超出全局屏幕范围"):
                executor._click(image_click)
            self.assertFalse(any(call[0] == "click" for call in backend.calls))

    def test_nested_excel_loops_execute(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            for filename, header, values in (
                ("外层.xlsx", "外层值", ["甲", "乙"]),
                ("内层.xlsx", "内层值", ["一", "二"]),
            ):
                book = Workbook()
                sheet = book.active
                sheet.append([header])
                for value in values:
                    sheet.append([value])
                book.save(directory / filename)
            outer = default_step("loop")
            outer.update({"excel_file": "外层.xlsx", "columns": ["外层值"]})
            inner = default_step("loop")
            inner.update({"excel_file": "内层.xlsx", "columns": ["内层值"]})
            hotkey = default_step("hotkey")
            hotkey["keys"] = "enter"
            write = default_step("excel_write")
            write.update({"column": "内层状态", "value": "{{外层值}}-{{内层值}}"})
            inner["children"] = [hotkey, write]
            outer["children"] = [inner]
            project = new_project("嵌套循环")
            project["settings"]["countdown"] = 0
            project["steps"] = [outer]
            backend = FakeBackend()
            events = []
            result = WorkflowExecutor(
                directory, project, lambda e, d: events.append((e, d)), backend=backend, clipboard=FakeClipboard()
            ).run()
            self.assertEqual([d["processed"] for e, d in events if e == "progress" and d["unit"] == "行"], [0, 1, 2])
            self.assertEqual(result.status, "completed")
            self.assertEqual(backend.calls.count(("hotkey", "enter")), 4)
            checked = load_workbook(directory / "内层.xlsx", data_only=True)
            self.assertEqual(checked.active["B2"].value, "乙-一")
            self.assertEqual(checked.active["B3"].value, "乙-二")
            checked.close()

    def test_nested_loop_failure_context_survives_frame_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            for filename, header in (("外层.xlsx", "外层值"), ("内层.xlsx", "内层值")):
                book = Workbook()
                sheet = book.active
                sheet.append([header])
                sheet.append(["测试"])
                book.save(directory / filename)

            outer = default_step("loop")
            outer.update({"name": "外层循环", "excel_file": "外层.xlsx", "columns": ["外层值"]})
            inner = default_step("loop")
            inner.update({"name": "内层循环", "excel_file": "内层.xlsx", "columns": ["内层值"]})
            failed = default_step("hotkey")
            failed.update({"name": "失败步骤", "keys": "f1", "before_wait": 0, "after_wait": 0})
            inner["children"] = [failed]
            outer["children"] = [inner]
            project = new_project("循环失败定位")
            project["settings"].update({"countdown": 0, "auto_error_screenshot": False})
            project["steps"] = [outer]

            class FailingBackend(FakeBackend):
                def hotkey(self, *keys: str) -> None:
                    raise RuntimeError("模拟循环失败")

            emitted: list[tuple[str, dict[str, object]]] = []
            result = WorkflowExecutor(
                directory,
                project,
                callback=lambda event, data: emitted.append((event, data)),
                backend=FailingBackend(),
            ).run()
            expected = [
                {"name": "外层循环", "mode": "excel", "sequence": 1, "row": 2},
                {"name": "内层循环", "mode": "excel", "sequence": 1, "row": 2},
            ]

            self.assertEqual(result.failure_loop_context, expected)
            self.assertEqual(result.errors, 1)
            finished = next(data for event, data in emitted if event == "finished")
            self.assertEqual(finished["failure_loop_context"], expected)
            summary = json.loads((result.run_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["failure_loop_context"], expected)
            events = [
                json.loads(line)
                for line in (result.run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            run_error = next(event for event in events if event["event"] == "run_error")
            self.assertEqual(run_error["failure_loop_context"], expected)

    def test_ocr_writes_result_to_context(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            image = Image.new("RGB", (330, 90), "white")
            font = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", 38)
            ImageDraw.Draw(image).text((12, 16), "OCR 123", font=font, fill="black")

            class OcrBackend(FakeBackend):
                def screenshot(self, region: object = None) -> Image.Image:
                    return image

            project = new_project("OCR测试")
            executor = WorkflowExecutor(Path(temp), project, backend=OcrBackend())
            context: dict[str, object] = {}
            step = default_step("ocr")
            step["contains_text"] = "OCR"
            executor._ocr(step, context)
            self.assertIn("OCR", str(context["OCR结果"]))


if __name__ == "__main__":
    unittest.main()
