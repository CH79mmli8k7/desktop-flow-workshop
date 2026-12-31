from __future__ import annotations

import tempfile
import threading
import unittest
import zipfile
from unittest.mock import patch
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import Workbook, load_workbook

from collaboration import (
    ClaimExpired,
    CollaborationError,
    Coordinator,
    CoordinatorClient,
    MemoryTaskStore,
    _token_hash,
    create_project_package,
    extract_project_package,
    export_tasks_to_excel,
    read_excel_rows,
    protect_secret,
    unprotect_secret,
)
from core import default_step, new_project, save_project
from executor import WorkflowExecutor


class FakeBackend:
    def hotkey(self, *_keys: str) -> None:
        return

    def getActiveWindowTitle(self) -> str:
        return ""


class BlockingBackend(FakeBackend):
    def __init__(self, fail_on: str = "") -> None:
        self.calls: list[tuple[str, ...]] = []
        self.first_call = threading.Event()
        self.release = threading.Event()
        self.fail_on = fail_on

    def hotkey(self, *keys: str) -> None:
        self.calls.append(keys)
        if len(self.calls) == 1:
            self.first_call.set()
            self.release.wait(2)
        if keys == (self.fail_on,):
            raise RuntimeError("模拟执行失败")


class CollaborationTests(unittest.TestCase):
    def test_stale_and_other_server_results_do_not_block_valid_outbox_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            outbox = Path(temp) / "pending.outbox"
            client = CoordinatorClient("local", fingerprint="aa", outbox_path=outbox)
            with patch.object(client, "_request", side_effect=CollaborationError("离线")):
                client.finish("stale", "sample", "completed", {})
                client.fingerprint = "bb"
                client.finish("other", "sample", "completed", {})
                client.fingerprint = "aa"
                client.finish("valid", "sample", "completed", {})
            with patch.object(client, "_request", side_effect=[ClaimExpired(), {}]) as send:
                self.assertEqual(client.flush_outbox(), 1)
                self.assertEqual([call.args[2]["task_id"] for call in send.call_args_list], ["stale", "valid"])
            self.assertEqual(len(outbox.read_text(encoding="utf-8").splitlines()), 2)

    def test_duplicate_keys_and_failed_rows_do_not_block_untried_rows(self) -> None:
        store = MemoryTaskStore()
        rows = [{"source_row": i, "payload": {"编号": value}} for i, value in enumerate(["A", "A", "B"], 2)]
        imported = store.import_rows("测试", "v1", ["编号"], rows)
        self.assertEqual((imported["added"], imported["updated"]), (2, 1))
        worker = store.register_worker("电脑", _token_hash("sample"))
        first = store.claim(imported["batch_id"], worker, "v1")
        store.finish(first["id"], first["claim_token"], "failed", {})
        second = store.claim(imported["batch_id"], worker, "v1")
        self.assertEqual(second["payload"]["编号"], "B")
        retry = store.claim(imported["batch_id"], worker, "v1")
        self.assertEqual(retry["id"], first["id"])

    def test_project_update_preserves_local_files_on_invalid_package_or_locked_project(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, target = root / "source", root / "target"
            project = new_project("旧版本")
            save_project(target, project)
            (target / "assets/template.png").write_bytes(b"old")
            project["name"] = "新版本"
            save_project(source, project)
            (source / "assets/template.png").write_bytes(b"new")
            archive = root / "project.zip"
            with zipfile.ZipFile(archive, "w") as package:
                package.writestr("assets/template.png", b"invalid")
            with self.assertRaises(CollaborationError):
                extract_project_package(archive, target)
            self.assertEqual((target / "assets/template.png").read_bytes(), b"old")
            create_project_package(source, archive)
            replace = Path.replace
            def locked(path, destination):
                if path == target / "project.json":
                    raise PermissionError("文件被占用")
                return replace(path, destination)
            with patch.object(Path, "replace", locked), self.assertRaises(PermissionError):
                extract_project_package(archive, target, project["id"])
            self.assertEqual((target / "assets/template.png").read_bytes(), b"old")
            self.assertIn("旧版本", (target / "project.json").read_text(encoding="utf-8"))
            extract_project_package(archive, target, project["id"])
            self.assertEqual((target / "assets/template.png").read_bytes(), b"new")

    def _store_with_batch(self, count: int = 20) -> tuple[MemoryTaskStore, str]:
        store = MemoryTaskStore()
        rows = [{"source_row": index + 2, "payload": {"编号": f"ID-{index:03d}", "姓名": f"用户{index}"}} for index in range(count)]
        result = store.import_rows("并发测试", "flow-v1", ["编号"], rows)
        return store, result["batch_id"]

    def test_secondary_limit_defaults_to_five_and_can_be_changed_by_main(self) -> None:
        store = MemoryTaskStore()
        workers = [
            store.register_worker(f"副电脑{index}", _token_hash(f"token-{index}"))
            for index in range(5)
        ]
        with self.assertRaisesRegex(CollaborationError, "上限（5 台）"):
            store.register_worker("第六台", _token_hash("six"))

        self.assertEqual(store.set_max_workers(6), 6)
        store.register_worker("第六台", _token_hash("six"))
        store.set_max_workers(5)
        store.set_worker_enabled(workers[0], False)
        with self.assertRaisesRegex(CollaborationError, "上限（5 台）"):
            store.set_worker_enabled(workers[0], True)

    def test_excel_import_deduplicates_and_exports_results(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "名单.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["编号", "姓名", "查询结果"])
            sheet.append(["001", "小王", ""])
            sheet.append(["002", "小李", ""])
            workbook.save(source)
            headers, rows = read_excel_rows(source)
            self.assertEqual(headers, ["编号", "姓名", "查询结果"])

            store = MemoryTaskStore()
            imported = store.import_rows("名单", "flow", ["编号"], rows)
            repeated = store.import_rows("名单", "flow", ["编号"], rows, imported["batch_id"])
            self.assertEqual((imported["added"], repeated["updated"]), (2, 2))

            token = "secret"
            worker = store.register_worker("电脑A", _token_hash(token))
            task = store.claim(imported["batch_id"], worker, "flow")
            self.assertIsNotNone(task)
            store.finish(task["id"], task["claim_token"], "completed", {"查询结果": "正常"})
            rows = store.export_rows(imported["batch_id"])
            rows[0]["claimed_at"] = datetime(2026, 8, 20, 3, 15, tzinfo=timezone.utc)
            target = export_tasks_to_excel(rows, Path(temp) / "导出.xlsx")
            exported = load_workbook(target, data_only=True)
            self.assertEqual(exported.sheetnames, ["任务数据", "统计汇总"])
            exported_headers = [cell.value for cell in exported["任务数据"][1]]
            self.assertIn("查询结果", exported_headers)
            self.assertNotIn("结果.查询结果", exported_headers)
            self.assertEqual(exported_headers.count("查询结果"), 1)
            result_column = exported_headers.index("查询结果") + 1
            self.assertEqual(exported["任务数据"].cell(2, result_column).value, "正常")
            self.assertEqual(exported["任务数据"]["C2"].value, "已完成")
            self.assertIsNone(exported["任务数据"]["F2"].value.tzinfo)
            self.assertEqual(exported["统计汇总"]["A2"].value, "已完成")
            exported.close()

    def test_failed_task_returns_to_pending_until_success(self) -> None:
        store, batch_id = self._store_with_batch(1)
        worker = store.register_worker("电脑A", _token_hash("secret"))
        task = store.claim(batch_id, worker, "flow-v1")
        first_token = task["claim_token"]

        store.finish(task["id"], first_token, "failed", {"处理结果": "半成品"}, "第一次失败")

        self.assertEqual(store.stats(batch_id)["pending"], 1)
        self.assertEqual(store.stats(batch_id)["failed"], 0)
        row = store.export_rows(batch_id)[0]
        self.assertEqual(row["result"], {})
        self.assertEqual(row["last_error"], "第一次失败")
        self.assertEqual(row["attempts"], 1)
        retried = store.claim(batch_id, worker, "flow-v1")
        self.assertNotEqual(retried["claim_token"], first_token)
        store.finish(retried["id"], retried["claim_token"], "completed", {"处理结果": "成功"})
        self.assertEqual(store.stats(batch_id)["completed"], 1)

    def test_ten_workers_claim_each_row_only_once(self) -> None:
        store, batch_id = self._store_with_batch(100)
        store.set_max_workers(10)
        workers = [store.register_worker(f"电脑{index}", _token_hash(f"token-{index}")) for index in range(10)]
        claimed: list[str] = []
        lock = threading.Lock()

        def run(worker_id: str) -> None:
            while task := store.claim(batch_id, worker_id, "flow-v1"):
                with lock:
                    claimed.append(task["id"])
                store.finish(task["id"], task["claim_token"], "completed", {})

        threads = [threading.Thread(target=run, args=(worker,)) for worker in workers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(claimed), 100)
        self.assertEqual(len(set(claimed)), 100)

    def test_main_rebinds_an_unstarted_batch_but_secondary_cannot(self) -> None:
        store, batch_id = self._store_with_batch(2)
        secondary = store.register_worker("副电脑", _token_hash("secondary"))
        with self.assertRaises(CollaborationError):
            store.claim(batch_id, secondary, "edited-flow")

        main = store.register_worker("主电脑", _token_hash("main"), role="main")
        task = store.claim(batch_id, main, "edited-flow")
        self.assertIsNotNone(task)
        self.assertEqual(store.batches[batch_id]["workflow_hash"], "edited-flow")

        store.finish(task["id"], task["claim_token"], "completed", {})
        with self.assertRaises(CollaborationError):
            store.claim(batch_id, main, "another-edit")

    def test_pairing_api_claims_and_finishes_task(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store, batch_id = self._store_with_batch(1)
            coordinator = Coordinator(store, temp, port=0)
            coordinator.start(host="127.0.0.1", tls=False)
            try:
                client = CoordinatorClient("127.0.0.1", coordinator.port, tls=False)
                admin = CoordinatorClient(
                    "127.0.0.1",
                    coordinator.port,
                    admin_token=coordinator.admin_token,
                    tls=False,
                )
                self.assertEqual(client.health()["max_workers"], 5)
                self.assertEqual(admin.set_max_workers(1), 1)
                client.pair(coordinator.new_pairing_code(), "副电脑")
                with self.assertRaisesRegex(CollaborationError, "上限（1 台）"):
                    CoordinatorClient("127.0.0.1", coordinator.port, tls=False).pair(
                        coordinator.new_pairing_code(), "第二台副电脑"
                    )
                task = client.claim(batch_id, "flow-v1")
                self.assertIsNotNone(task)
                client.finish(task["id"], task["claim_token"], "completed", {"状态": "完成"})
                self.assertEqual(client.stats(batch_id)["completed"], 1)
            finally:
                coordinator.stop()

    def test_tls_fingerprint_and_windows_secret_protection(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            coordinator = Coordinator(MemoryTaskStore(), temp, port=0)
            coordinator.start(host="127.0.0.1", tls=True)
            try:
                client = CoordinatorClient(
                    "127.0.0.1", coordinator.port, coordinator.fingerprint, tls=True
                )
                self.assertTrue(client.health()["ok"])
                with self.assertRaisesRegex(Exception, "证书指纹不匹配"):
                    CoordinatorClient("127.0.0.1", coordinator.port, "00" * 32, tls=True).health()
            finally:
                coordinator.stop()
            protected = protect_secret("数据库密码-123")
            self.assertNotIn("数据库密码", protected)
            self.assertEqual(unprotect_secret(protected), "数据库密码-123")

    def test_completion_is_queued_while_main_computer_is_offline(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store, batch_id = self._store_with_batch(1)
            coordinator = Coordinator(store, root / "server", port=0)
            coordinator.start(host="127.0.0.1", tls=True)
            port = coordinator.port
            client = CoordinatorClient("127.0.0.1", port, coordinator.fingerprint, outbox_path=root / "pending.outbox")
            client.pair(coordinator.new_pairing_code(), "副电脑")
            task = client.claim(batch_id, "flow-v1")
            coordinator.stop()
            client.finish(task["id"], task["claim_token"], "completed", {"状态": "完成"})
            self.assertTrue((root / "pending.outbox").exists())

            restarted = Coordinator(store, root / "server", port=port)
            restarted.start(host="127.0.0.1", tls=True)
            try:
                self.assertEqual(client.flush_outbox(), 1)
                self.assertEqual(store.stats(batch_id)["completed"], 1)
            finally:
                restarted.stop()

    def test_failed_completion_is_requeued_after_offline_outbox_flush(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store, batch_id = self._store_with_batch(1)
            coordinator = Coordinator(store, root / "server", port=0)
            coordinator.start(host="127.0.0.1", tls=False)
            port = coordinator.port
            client = CoordinatorClient("127.0.0.1", port, outbox_path=root / "pending.outbox", tls=False)
            client.pair(coordinator.new_pairing_code(), "副电脑")
            task = client.claim(batch_id, "flow-v1")
            coordinator.stop()
            client.finish(task["id"], task["claim_token"], "failed", {"结果": "半成品"}, "界面未找到")

            restarted = Coordinator(store, root / "server", port=port)
            restarted.start(host="127.0.0.1", tls=False)
            try:
                self.assertEqual(client.flush_outbox(), 1)
                self.assertEqual(store.stats(batch_id)["pending"], 1)
                row = store.export_rows(batch_id)[0]
                self.assertEqual(row["result"], {})
                self.assertEqual(row["last_error"], "界面未找到")
            finally:
                restarted.stop()

    def test_main_publishes_and_secondary_downloads_project(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project_dir = root / "source"
            project = new_project("协同项目")
            project["steps"] = [default_step("wait")]
            save_project(project_dir, project)
            package = create_project_package(project_dir, root / "source.zip")
            store = MemoryTaskStore()
            coordinator = Coordinator(store, root / "server", port=0)
            coordinator.start(host="127.0.0.1", tls=False)
            try:
                admin = CoordinatorClient(
                    "127.0.0.1", coordinator.port, admin_token=coordinator.admin_token, tls=False
                )
                admin.publish_project(project["id"], project["name"], "flow", package)
                worker = CoordinatorClient("127.0.0.1", coordinator.port, tls=False)
                worker.pair(admin.new_pairing_code(), "副电脑")
                self.assertEqual(worker.list_projects()[0]["name"], "协同项目")
                downloaded, _metadata = worker.download_project(project["id"], root / "download.zip")
                destination = extract_project_package(downloaded, root / "destination")
                self.assertEqual((destination / "project.json").exists(), True)
            finally:
                coordinator.stop()

    def test_single_step_claims_only_one_row_with_original_fingerprint(self) -> None:
        from unittest.mock import Mock
        client = Mock()
        client.stats.side_effect = [
            {"completed": 3, "skipped": 1, "pending": 2, "running": 1},
            {"completed": 4, "skipped": 1, "pending": 1, "running": 1},
        ]
        client.claim.side_effect = [{"id": "1", "claim_token": "sample", "payload": {}}, None]
        project = new_project()
        project["settings"]["countdown"] = 0
        project["steps"] = [dict(default_step("loop"), source_mode="collaboration", batch_id="sample")]
        with tempfile.TemporaryDirectory() as temp:
            events = []
            executor = WorkflowExecutor(
                Path(temp), project, lambda e, d: events.append((e, d)), backend=FakeBackend(), collaboration=client
            )
            executor.single_step = True
            executor.collaboration_fingerprint = "original"
            self.assertEqual(executor.run().status, "completed")
            client.claim.assert_called_once_with("sample", "original")
            client.finish.assert_called_once_with("1", "sample", "completed", {})
            progress = [d for e, d in events if e == "progress"]
            self.assertEqual(progress[-1], {"unit": "批次", "processed": 5, "total": 7})
            self.assertEqual(progress[-2]["processed"], 4)

    def test_required_result_only_accepts_a_fresh_nonempty_write(self) -> None:
        from unittest.mock import Mock
        from core import validate_project

        project = new_project()
        project["settings"].update(countdown=0, auto_error_screenshot=False)
        loop = dict(default_step("loop"), before_wait=0, source_mode="collaboration",
                    batch_id="fixture", required_result_column=" 处理状态 ")
        project["steps"] = [loop]
        write = dict(default_step("excel_write"), column="处理状态\n", value="{{新值}}", before_wait=0)
        loop["children"] = [dict(write, enabled=False)]
        self.assertTrue(any("必填结果列" in e for e in validate_project(project)))
        loop["children"] = [write]
        for text, expected in [("  ", "failed"), ("0", "completed")]:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as temp:
                client = Mock()
                client.stats.return_value = {"pending": 1}
                client.claim.side_effect = [
                    {"id": "job", "claim_token": "sample", "source_row": 12,
                     "payload": {"处理状态": "旧值", "新值": text}}, None,
                ]
                result = WorkflowExecutor(Path(temp), project, backend=FakeBackend(), collaboration=client).run()
                self.assertEqual(result.status, expected)
                client.finish.assert_called_once()
                self.assertEqual(client.finish.call_args.args[2], expected)
                if expected == "failed":
                    self.assertIn("必填结果列", result.message)
                    self.assertEqual(result.failure_loop_context[-1]["row"], 12)

    def test_collaboration_loop_writes_result_to_database(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store, batch_id = self._store_with_batch(2)
            token = "main-token"
            worker_id = store.register_worker("主电脑", _token_hash(token), role="main")

            class LocalClient:
                def stats(self, selected_batch: str):
                    return store.stats(selected_batch)

                def claim(self, selected_batch: str, fingerprint: str):
                    batch = store.batches[selected_batch]
                    batch["workflow_hash"] = fingerprint
                    return store.claim(selected_batch, worker_id, fingerprint)

                def heartbeat(self, task_id: str, claim_token: str):
                    return store.heartbeat(task_id, claim_token)

                def finish(self, task_id: str, claim_token: str, status: str, result: dict, error: str = ""):
                    return store.finish(task_id, claim_token, status, result, error)

            loop = default_step("loop")
            loop.update({"source_mode": "collaboration", "batch_id": batch_id})
            write = default_step("excel_write")
            write.update({"column": "处理状态", "value": "完成-{{姓名}}"})
            loop["children"] = [write]
            project = new_project("协同执行")
            project["settings"]["countdown"] = 0
            project["steps"] = [loop]
            result = WorkflowExecutor(Path(temp), project, backend=FakeBackend(), collaboration=LocalClient()).run()
            self.assertEqual(result.status, "completed")
            rows = store.export_rows(batch_id)
            self.assertEqual([row["result"]["处理状态"] for row in rows], ["完成-用户0", "完成-用户1"])

    def test_collaboration_pause_finishes_claimed_row_and_failure_still_requeues(self) -> None:
        class LocalClient:
            def __init__(self, store: MemoryTaskStore, worker_id: str) -> None:
                self.store = store
                self.worker_id = worker_id

            def stats(self, selected_batch: str):
                return self.store.stats(selected_batch)

            def claim(self, selected_batch: str, fingerprint: str):
                self.store.batches[selected_batch]["workflow_hash"] = fingerprint
                return self.store.claim(selected_batch, self.worker_id, fingerprint)

            def heartbeat(self, task_id: str, claim_token: str):
                return self.store.heartbeat(task_id, claim_token)

            def finish(self, task_id: str, claim_token: str, status: str, result: dict, error: str = ""):
                return self.store.finish(task_id, claim_token, status, result, error)

        def project_for(batch_id: str) -> dict:
            loop = default_step("loop")
            loop.update({"source_mode": "collaboration", "batch_id": batch_id})
            first = default_step("hotkey")
            first.update({"keys": "f1", "before_wait": 0, "after_wait": 0})
            second = default_step("hotkey")
            second.update({"keys": "f2", "before_wait": 0, "after_wait": 0})
            loop["children"] = [first, second]
            project = new_project("协同安全暂停")
            project["settings"]["countdown"] = 0
            project["steps"] = [loop]
            return project

        with tempfile.TemporaryDirectory() as temp:
            store, batch_id = self._store_with_batch(2)
            worker_id = store.register_worker("主电脑", _token_hash("main"), role="main")
            backend = BlockingBackend()
            paused = threading.Event()

            def callback(_event: str, data: dict) -> None:
                if data.get("status") == "paused":
                    paused.set()

            executor = WorkflowExecutor(
                Path(temp), project_for(batch_id), callback=callback, backend=backend,
                collaboration=LocalClient(store, worker_id),
            )
            results = []
            worker = threading.Thread(target=lambda: results.append(executor.run()))
            worker.start()
            self.assertTrue(backend.first_call.wait(2))
            executor.request_pause()
            backend.release.set()
            self.assertTrue(paused.wait(2))
            self.assertEqual(store.stats(batch_id)["completed"], 1)
            self.assertEqual(store.stats(batch_id)["pending"], 1)
            executor.resume()
            worker.join(2)
            self.assertEqual(results[0].status, "completed")
            self.assertEqual(store.stats(batch_id)["completed"], 2)

            store, batch_id = self._store_with_batch(1)
            worker_id = store.register_worker("主电脑", _token_hash("main"), role="main")
            backend = BlockingBackend(fail_on="f2")
            executor = WorkflowExecutor(
                Path(temp), project_for(batch_id), backend=backend,
                collaboration=LocalClient(store, worker_id),
            )
            results = []
            worker = threading.Thread(target=lambda: results.append(executor.run()))
            worker.start()
            self.assertTrue(backend.first_call.wait(2))
            executor.request_pause()
            backend.release.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(results[0].status, "failed")
            self.assertEqual(store.stats(batch_id)["pending"], 1)


if __name__ == "__main__":
    unittest.main()
