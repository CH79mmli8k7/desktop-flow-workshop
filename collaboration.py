from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import http.client
import json
import tempfile
import secrets
import socket
import ssl
import sys
import threading
import time
import uuid
import zipfile
from ctypes import wintypes
from dataclasses import dataclass
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from core import PROJECT_FILE, excel_headers, load_project, save_workbook


DISCOVERY_PORT = 39841
SERVICE_PORT = 39842
DISCOVERY_MAGIC = "DESKTOP_FLOW_DISCOVERY_V1"
DEFAULT_MAX_SECONDARIES = 5
MAX_SECONDARIES = 999
LEASE_SECONDS = 600


class CollaborationError(RuntimeError):
    pass


class ClaimExpired(CollaborationError):
    pass


def validate_secondary_limit(value: Any) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError) as exc:
        raise CollaborationError("允许副电脑数量必须是整数") from exc
    if not 0 <= limit <= MAX_SECONDARIES:
        raise CollaborationError(f"允许副电脑数量必须在 0 至 {MAX_SECONDARIES} 台之间")
    return limit


def _json_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (date, datetime_time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    return value


def workflow_fingerprint(project: dict[str, Any]) -> str:
    def clean_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        cleaned: list[dict[str, Any]] = []
        for original in steps:
            step = dict(original)
            if step.get("type") == "loop" and step.get("source_mode") == "collaboration":
                for key in ("batch_id", "excel_file", "sheet", "header_row", "start_row", "end_row", "columns", "skip_empty"):
                    step.pop(key, None)
            for branch in ("children", "found_steps", "missing_steps"):
                if branch in step:
                    step[branch] = clean_steps(step[branch])
            cleaned.append(step)
        return cleaned

    payload = {
        "name": project.get("name", ""),
        "steps": clean_steps(project.get("steps", [])),
        "target_window_title": project.get("settings", {}).get("target_window_title", ""),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def read_excel_rows(
    path: str | Path,
    sheet_name: str = "",
    header_row: int = 1,
    start_row: int = 0,
    end_row: int = 0,
) -> tuple[list[str], list[dict[str, Any]]]:
    from openpyxl import load_workbook

    workbook = load_workbook(Path(path), read_only=True, data_only=True)
    try:
        if sheet_name and sheet_name not in workbook.sheetnames:
            raise ValueError(f"工作表不存在：{sheet_name}")
        sheet = workbook[sheet_name] if sheet_name else workbook.active
        header_row = max(1, int(header_row or 1))
        headers = excel_headers(sheet, header_row)
        first = max(header_row + 1, int(start_row or header_row + 1))
        last = min(sheet.max_row, int(end_row)) if int(end_row or 0) > 0 else sheet.max_row
        rows: list[dict[str, Any]] = []
        data = sheet.iter_rows(min_row=first, max_row=last, max_col=len(headers), values_only=True)
        for row_number, row in enumerate(data, start=first):
            values = {name: _json_value(value) for name, value in zip(headers, row) if name}
            if any(value not in ("", None) for value in values.values()):
                rows.append({"source_row": row_number, "payload": values})
        return [name for name in headers if name], rows
    finally:
        workbook.close()


def business_key(payload: dict[str, Any], key_columns: list[str]) -> str:
    missing = [column for column in key_columns if column not in payload]
    if missing:
        raise ValueError("唯一键列不存在：" + "、".join(missing))
    values = [str(payload.get(column, "")).strip() for column in key_columns]
    if not key_columns or not any(values):
        raise ValueError("唯一键不能为空")
    raw = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def export_tasks_to_excel(rows: list[dict[str, Any]], target: str | Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)

    def safe_cell(value: Any) -> Any:
        if isinstance(value, datetime) and value.tzinfo is not None:
            return value.astimezone().replace(tzinfo=None)
        if isinstance(value, datetime_time) and value.tzinfo is not None:
            return value.replace(tzinfo=None)
        return "'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@")) else value

    status_labels = {
        "pending": "待执行",
        "running": "执行中",
        "completed": "已完成",
        "skipped": "已跳过",
        "failed": "失败",
        "review": "待确认",
    }

    def status_text(value: Any) -> str:
        status = str(value or "")
        return status_labels.get(status, status or "未知")

    payload_columns: list[str] = []
    result_columns: list[str] = []
    for row in rows:
        for key in row.get("payload", {}):
            if key not in payload_columns:
                payload_columns.append(key)
        for key in row.get("result", {}):
            if key not in result_columns:
                result_columns.append(key)
    workbook = Workbook(write_only=False)
    tasks = workbook.active
    tasks.title = "任务数据"
    fixed = ["批次", "原始行号", "状态", "执行电脑", "重试次数", "领取时间", "完成时间", "最后错误"]
    data_columns = payload_columns + [name for name in result_columns if name not in payload_columns]
    headers = fixed + data_columns
    tasks.append([safe_cell(header) for header in headers])
    for row in rows:
        tasks.append(
            [safe_cell(value) for value in [
                row.get("batch_name", ""),
                row.get("source_row", ""),
                status_text(row.get("status")),
                row.get("worker_name", ""),
                row.get("attempts", 0),
                row.get("claimed_at", ""),
                row.get("completed_at", ""),
                row.get("last_error", ""),
                *(
                    row.get("result", {}).get(name, row.get("payload", {}).get(name, ""))
                    for name in data_columns
                ),
            ]]
        )
    header_fill = PatternFill("solid", fgColor="1F4E78")
    for cell in tasks[1]:
        cell.fill = header_fill
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center")
    tasks.freeze_panes = "A2"
    tasks.auto_filter.ref = tasks.dimensions
    for column in tasks.columns:
        width = min(42, max(10, max(len(str(cell.value or "")) for cell in column) + 2))
        tasks.column_dimensions[column[0].column_letter].width = width

    summary = workbook.create_sheet("统计汇总")
    counts: dict[str, int] = {}
    workers: dict[str, int] = {}
    for row in rows:
        status = status_text(row.get("status"))
        worker = str(row.get("worker_name", "未分配") or "未分配")
        counts[status] = counts.get(status, 0) + 1
        workers[worker] = workers.get(worker, 0) + 1
    summary.append(["状态", "数量"])
    for key, value in sorted(counts.items()):
        summary.append([safe_cell(key), value])
    summary.append([])
    summary.append(["执行电脑", "处理数量"])
    for key, value in sorted(workers.items()):
        summary.append([safe_cell(key), value])
    summary.column_dimensions["A"].width = 28
    summary.column_dimensions["B"].width = 14
    try:
        save_workbook(workbook, target)
    finally:
        workbook.close()
    return target


def create_project_package(project_dir: str | Path, target: str | Path) -> Path:
    project_dir = Path(project_dir)
    target = Path(target)
    if not (project_dir / "project.json").exists():
        raise FileNotFoundError("项目目录中没有 project.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(project_dir / "project.json", "project.json")
        assets = project_dir / "assets"
        if assets.exists():
            for path in assets.rglob("*"):
                if path.is_file():
                    archive.write(path, path.relative_to(project_dir).as_posix())
    return target


def extract_project_package(package: str | Path, destination: str | Path, expected_id: str = "") -> Path:
    package = Path(package)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        staging = Path(temporary) / "incoming"
        with zipfile.ZipFile(package) as archive:
            if PROJECT_FILE not in archive.namelist():
                raise CollaborationError("下载的项目包缺少 project.json")
            for member in archive.infolist():
                path = Path(member.filename)
                if path.drive or path.root or ".." in path.parts or not path.parts:
                    raise CollaborationError("项目包包含不安全的文件路径")
                if member.filename != PROJECT_FILE and path.parts[0] != "assets":
                    raise CollaborationError("项目包包含非项目文件")
            archive.extractall(staging)
        project = load_project(staging)
        if expected_id and project.get("id") != expected_id:
            raise CollaborationError("下载的项目编号不匹配")
        if not destination.exists():
            staging.rename(destination)
            return destination
        if any(destination.iterdir()) and load_project(destination)["id"] != project["id"]:
            raise CollaborationError("目标目录包含其他项目，请更换保存位置")
        # 模板和项目配置一起更新，失败时回滚已替换的文件，保留本机运行记录。
        installed = []
        try:
            files = [file for file in (staging / "assets").rglob("*") if file.is_file()]
            for source in [*files, staging / PROJECT_FILE]:
                relative = source.relative_to(staging)
                target = destination / relative
                if destination.resolve() not in target.resolve().parents or target.is_dir():
                    raise CollaborationError("目标文件位置无效")
                target.parent.mkdir(parents=True, exist_ok=True)
                backup = Path(temporary) / "previous" / relative
                if target.exists():
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    target.replace(backup)
                installed.append((target, backup))
                source.replace(target)
        except Exception:
            for target, backup in reversed(installed):
                if backup.exists():
                    backup.replace(target)
                else:
                    target.unlink(missing_ok=True)
            raise
    return destination


class MemoryTaskStore:
    """In-memory store for automated checks; production uses PostgresTaskStore."""

    def __init__(self, max_workers: int = DEFAULT_MAX_SECONDARIES) -> None:
        self.lock = threading.Lock()
        self.max_workers = validate_secondary_limit(max_workers)
        self.batches: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.workers: dict[str, dict[str, Any]] = {}

    def initialize(self) -> None:
        return

    def register_worker(self, name: str, token_hash: str, role: str = "secondary") -> str:
        with self.lock:
            enabled = [worker for worker in self.workers.values() if worker["enabled"] and worker.get("role") == "secondary"]
            if role == "secondary" and len(enabled) >= self.max_workers:
                raise CollaborationError(f"副电脑数量已达到主电脑设置的上限（{self.max_workers} 台）")
            worker_id = uuid.uuid4().hex
            self.workers[worker_id] = {
                "id": worker_id,
                "name": name,
                "token_hash": token_hash,
                "enabled": True,
                "role": role,
            }
            return worker_id

    def get_max_workers(self) -> int:
        return self.max_workers

    def set_max_workers(self, value: int) -> int:
        with self.lock:
            self.max_workers = validate_secondary_limit(value)
            return self.max_workers

    def authenticate(self, worker_id: str, token: str) -> bool:
        worker = self.workers.get(worker_id)
        return bool(worker and worker["enabled"] and hmac.compare_digest(worker["token_hash"], _token_hash(token)))

    def list_workers(self) -> list[dict[str, Any]]:
        with self.lock:
            return [
                {"id": item["id"], "name": item["name"], "role": item.get("role", "secondary"), "enabled": item["enabled"]}
                for item in self.workers.values()
            ]

    def set_worker_enabled(self, worker_id: str, enabled: bool) -> bool:
        with self.lock:
            worker = self.workers.get(worker_id)
            if worker:
                if enabled and not worker["enabled"] and worker.get("role") == "secondary":
                    count = sum(
                        item["enabled"] and item.get("role") == "secondary"
                        for item in self.workers.values()
                    )
                    if count >= self.max_workers:
                        raise CollaborationError(f"副电脑数量已达到主电脑设置的上限（{self.max_workers} 台）")
                worker["enabled"] = enabled
            return bool(worker)

    def import_rows(
        self,
        batch_name: str,
        workflow_hash: str,
        key_columns: list[str],
        rows: list[dict[str, Any]],
        batch_id: str = "",
    ) -> dict[str, Any]:
        with self.lock:
            keyed_rows = [(business_key(item["payload"], key_columns), item) for item in rows]
            batch_id = batch_id or uuid.uuid4().hex
            batch = self.batches.setdefault(
                batch_id,
                {"id": batch_id, "name": batch_name, "workflow_hash": workflow_hash, "key_columns": key_columns},
            )
            batch.update({"name": batch_name, "workflow_hash": workflow_hash, "key_columns": key_columns})
            existing = {(task["batch_id"], task["business_key"]): task for task in self.tasks.values()}
            added = updated = ignored = 0
            for key, item in keyed_rows:
                task = existing.get((batch_id, key))
                if task is None:
                    task_id = uuid.uuid4().hex
                    self.tasks[task_id] = {
                        "id": task_id,
                        "batch_id": batch_id,
                        "business_key": key,
                        "source_row": item["source_row"],
                        "payload": dict(item["payload"]),
                        "result": {},
                        "status": "pending",
                        "worker_id": "",
                        "worker_name": "",
                        "claim_token": "",
                        "attempts": 0,
                        "last_error": "",
                        "claimed_at": "",
                        "completed_at": "",
                        "lease_until": None,
                    }
                    existing[(batch_id, key)] = self.tasks[task_id]
                    added += 1
                elif task["status"] in {"pending", "failed"}:
                    task.update(payload=dict(item["payload"]), source_row=item["source_row"])
                    updated += 1
                else:
                    ignored += 1
            return {"batch_id": batch_id, "added": added, "updated": updated, "ignored": ignored}

    def list_batches(self) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(item) for item in self.batches.values()]

    def claim(self, batch_id: str, worker_id: str, workflow_hash: str, lease_seconds: int = LEASE_SECONDS) -> dict[str, Any] | None:
        with self.lock:
            now = datetime.now(timezone.utc)
            for expired in self.tasks.values():
                if expired["status"] == "running" and expired.get("lease_until") and expired["lease_until"] < now:
                    expired.update(status="review", last_error="执行电脑心跳超时，需人工确认", lease_until=None)
            batch = self.batches.get(batch_id)
            if not batch:
                raise CollaborationError("任务批次不存在")
            worker = self.workers.get(worker_id)
            if not worker or not worker["enabled"]:
                raise CollaborationError("执行电脑未授权")
            if workflow_hash and batch["workflow_hash"] != workflow_hash:
                started = any(
                    task["batch_id"] == batch_id and task["status"] != "pending"
                    for task in self.tasks.values()
                )
                if worker.get("role") == "main" and not started:
                    batch["workflow_hash"] = workflow_hash
                else:
                    raise CollaborationError("项目版本与任务批次不一致，请在主电脑同步最新项目")
            candidates = sorted(
                (task for task in self.tasks.values() if task["batch_id"] == batch_id and task["status"] == "pending"),
                key=lambda item: (item["attempts"], item["source_row"]),
            )
            if not candidates:
                return None
            task = candidates[0]
            token = secrets.token_urlsafe(24)
            task.update(
                status="running",
                worker_id=worker_id,
                worker_name=worker["name"],
                claim_token=token,
                attempts=task["attempts"] + 1,
                claimed_at=now.isoformat(),
                lease_until=now + timedelta(seconds=lease_seconds),
            )
            return {
                "id": task["id"],
                "source_row": task["source_row"],
                "payload": dict(task["payload"]),
                "claim_token": token,
            }

    def heartbeat(self, task_id: str, claim_token: str, lease_seconds: int = LEASE_SECONDS) -> bool:
        with self.lock:
            task = self.tasks.get(task_id)
            if not task or task["status"] not in {"running", "review"} or task["claim_token"] != claim_token:
                return False
            task["lease_until"] = datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
            return True

    def finish(self, task_id: str, claim_token: str, status: str, result: dict[str, Any], error: str = "") -> bool:
        if status not in {"completed", "skipped", "failed", "review"}:
            raise ValueError(f"无效任务状态：{status}")
        with self.lock:
            task = self.tasks.get(task_id)
            if not task or task["status"] not in {"running", "review"} or task["claim_token"] != claim_token:
                return False
            if status == "failed":
                task.update(
                    status="pending",
                    result={},
                    last_error=error,
                    claim_token="",
                    completed_at="",
                    lease_until=None,
                )
                return True
            task.update(
                status=status,
                result=dict(result),
                last_error=error,
                completed_at=datetime.now(timezone.utc).isoformat(),
                lease_until=None,
            )
            return True

    def stats(self, batch_id: str = "") -> dict[str, int]:
        with self.lock:
            result = {key: 0 for key in ("pending", "running", "completed", "skipped", "failed", "review")}
            for task in self.tasks.values():
                if not batch_id or task["batch_id"] == batch_id:
                    result[task["status"]] = result.get(task["status"], 0) + 1
            return result

    def export_rows(self, batch_id: str = "", status: str = "") -> list[dict[str, Any]]:
        with self.lock:
            rows = []
            for task in sorted(self.tasks.values(), key=lambda item: (item["batch_id"], item["source_row"])):
                if batch_id and task["batch_id"] != batch_id:
                    continue
                if status and task["status"] != status:
                    continue
                row = dict(task)
                row["batch_name"] = self.batches[task["batch_id"]]["name"]
                rows.append(row)
            return rows

    def requeue_review(self, batch_id: str) -> int:
        with self.lock:
            changed = 0
            for task in self.tasks.values():
                if task["batch_id"] == batch_id and task["status"] == "review":
                    task.update(status="pending", worker_id="", worker_name="", claim_token="", lease_until=None)
                    changed += 1
            return changed


class PostgresTaskStore:
    def __init__(self, dsn: str, max_workers: int = DEFAULT_MAX_SECONDARIES) -> None:
        self.dsn = dsn
        self.default_max_workers = validate_secondary_limit(max_workers)

    def _connect(self):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise CollaborationError("PostgreSQL 驱动未安装，请重新运行安装程序") from exc
        return psycopg.connect(self.dsn, row_factory=dict_row)

    def initialize(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS automation_batches (
            id uuid PRIMARY KEY, name text NOT NULL, workflow_hash text NOT NULL,
            key_columns jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE TABLE IF NOT EXISTS automation_workers (
            id uuid PRIMARY KEY, name text NOT NULL, token_hash text NOT NULL UNIQUE, role text NOT NULL DEFAULT 'secondary',
            enabled boolean NOT NULL DEFAULT true, paired_at timestamptz NOT NULL DEFAULT now(), last_seen timestamptz
        );
        CREATE TABLE IF NOT EXISTS automation_tasks (
            id uuid PRIMARY KEY, batch_id uuid NOT NULL REFERENCES automation_batches(id) ON DELETE CASCADE,
            business_key text NOT NULL, source_row integer NOT NULL, payload jsonb NOT NULL, result jsonb NOT NULL DEFAULT '{}'::jsonb,
            status text NOT NULL DEFAULT 'pending', worker_id uuid REFERENCES automation_workers(id), claim_token text,
            attempts integer NOT NULL DEFAULT 0, last_error text NOT NULL DEFAULT '', claimed_at timestamptz,
            completed_at timestamptz, lease_until timestamptz, created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE(batch_id, business_key), CHECK(status IN ('pending','running','completed','skipped','failed','review'))
        );
        CREATE INDEX IF NOT EXISTS automation_tasks_claim_idx ON automation_tasks(batch_id, status, source_row);
        CREATE TABLE IF NOT EXISTS automation_task_events (
            id bigserial PRIMARY KEY, task_id uuid REFERENCES automation_tasks(id) ON DELETE CASCADE,
            event text NOT NULL, worker_id uuid, details jsonb NOT NULL DEFAULT '{}'::jsonb, created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE TABLE IF NOT EXISTS automation_settings (
            key text PRIMARY KEY, value text NOT NULL
        );
        ALTER TABLE automation_workers ADD COLUMN IF NOT EXISTS role text NOT NULL DEFAULT 'secondary';
        """
        with self._connect() as connection:
            connection.execute(schema)
            connection.execute(
                "INSERT INTO automation_settings(key,value) VALUES ('max_workers',%s) ON CONFLICT(key) DO NOTHING",
                (str(self.default_max_workers),),
            )

    def get_max_workers(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM automation_settings WHERE key='max_workers'"
            ).fetchone()
            return validate_secondary_limit(row["value"] if row else self.default_max_workers)

    def set_max_workers(self, value: int) -> int:
        limit = validate_secondary_limit(value)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO automation_settings(key,value) VALUES ('max_workers',%s) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(limit),),
            )
        return limit

    def register_worker(self, name: str, token_hash: str, role: str = "secondary") -> str:
        with self._connect() as connection:
            if role == "secondary":
                limit = validate_secondary_limit(
                    connection.execute(
                        "SELECT value FROM automation_settings WHERE key='max_workers' FOR UPDATE"
                    ).fetchone()["value"]
                )
                count = connection.execute(
                    "SELECT count(*) AS count FROM automation_workers WHERE enabled AND role='secondary'"
                ).fetchone()["count"]
                if count >= limit:
                    raise CollaborationError(f"副电脑数量已达到主电脑设置的上限（{limit} 台）")
            worker_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO automation_workers(id,name,token_hash,role) VALUES (%s,%s,%s,%s)",
                (worker_id, name, token_hash, role),
            )
            return worker_id

    def authenticate(self, worker_id: str, token: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "UPDATE automation_workers SET last_seen=now() WHERE id=%s AND enabled RETURNING token_hash",
                (worker_id,),
            ).fetchone()
            return bool(row and hmac.compare_digest(row["token_hash"], _token_hash(token)))

    def list_workers(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            return list(
                connection.execute(
                    "SELECT id::text,name,role,enabled,paired_at,last_seen FROM automation_workers ORDER BY paired_at"
                )
            )

    def set_worker_enabled(self, worker_id: str, enabled: bool) -> bool:
        with self._connect() as connection:
            worker = connection.execute(
                "SELECT role,enabled FROM automation_workers WHERE id=%s", (worker_id,)
            ).fetchone()
            if not worker:
                return False
            if enabled and not worker["enabled"] and worker["role"] == "secondary":
                limit = validate_secondary_limit(
                    connection.execute(
                        "SELECT value FROM automation_settings WHERE key='max_workers' FOR UPDATE"
                    ).fetchone()["value"]
                )
                count = connection.execute(
                    "SELECT count(*) AS count FROM automation_workers WHERE enabled AND role='secondary'"
                ).fetchone()["count"]
                if count >= limit:
                    raise CollaborationError(f"副电脑数量已达到主电脑设置的上限（{limit} 台）")
            return bool(
                connection.execute(
                    "UPDATE automation_workers SET enabled=%s WHERE id=%s RETURNING id", (enabled, worker_id)
                ).fetchone()
            )

    def import_rows(
        self,
        batch_name: str,
        workflow_hash: str,
        key_columns: list[str],
        rows: list[dict[str, Any]],
        batch_id: str = "",
    ) -> dict[str, Any]:
        from psycopg.types.json import Jsonb

        batch_id = batch_id or str(uuid.uuid4())
        added = updated = ignored = 0
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO automation_batches(id,name,workflow_hash,key_columns) VALUES (%s,%s,%s,%s)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name, workflow_hash=excluded.workflow_hash,
                   key_columns=excluded.key_columns, updated_at=now()""",
                (batch_id, batch_name, workflow_hash, Jsonb(key_columns)),
            )
            for item in rows:
                key = business_key(item["payload"], key_columns)
                existing = connection.execute(
                    "SELECT status FROM automation_tasks WHERE batch_id=%s AND business_key=%s FOR UPDATE", (batch_id, key)
                ).fetchone()
                if not existing:
                    connection.execute(
                        "INSERT INTO automation_tasks(id,batch_id,business_key,source_row,payload) VALUES (%s,%s,%s,%s,%s)",
                        (str(uuid.uuid4()), batch_id, key, item["source_row"], Jsonb(item["payload"])),
                    )
                    added += 1
                elif existing["status"] in {"pending", "failed"}:
                    connection.execute(
                        "UPDATE automation_tasks SET source_row=%s,payload=%s,status='pending',last_error='' WHERE batch_id=%s AND business_key=%s",
                        (item["source_row"], Jsonb(item["payload"]), batch_id, key),
                    )
                    updated += 1
                else:
                    ignored += 1
        return {"batch_id": batch_id, "added": added, "updated": updated, "ignored": ignored}

    def list_batches(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            return list(connection.execute("SELECT id::text,name,workflow_hash,key_columns FROM automation_batches ORDER BY created_at DESC"))

    def claim(self, batch_id: str, worker_id: str, workflow_hash: str, lease_seconds: int = LEASE_SECONDS) -> dict[str, Any] | None:
        token = secrets.token_urlsafe(24)
        with self._connect() as connection:
            connection.execute(
                """UPDATE automation_tasks SET status='review',last_error='执行电脑心跳超时，需人工确认',lease_until=NULL
                   WHERE status='running' AND lease_until < now()"""
            )
            batch = connection.execute("SELECT workflow_hash FROM automation_batches WHERE id=%s", (batch_id,)).fetchone()
            if not batch:
                raise CollaborationError("任务批次不存在")
            worker = connection.execute(
                "SELECT role,enabled FROM automation_workers WHERE id=%s", (worker_id,)
            ).fetchone()
            if not worker or not worker["enabled"]:
                raise CollaborationError("执行电脑未授权")
            if workflow_hash and batch["workflow_hash"] != workflow_hash:
                started = connection.execute(
                    "SELECT 1 FROM automation_tasks WHERE batch_id=%s AND status<>'pending' LIMIT 1",
                    (batch_id,),
                ).fetchone()
                if worker["role"] == "main" and not started:
                    connection.execute(
                        "UPDATE automation_batches SET workflow_hash=%s,updated_at=now() WHERE id=%s",
                        (workflow_hash, batch_id),
                    )
                else:
                    raise CollaborationError("项目版本与任务批次不一致，请在主电脑同步最新项目")
            row = connection.execute(
                """WITH next_task AS (
                       SELECT id FROM automation_tasks WHERE batch_id=%s AND status='pending'
                       ORDER BY attempts,source_row FOR UPDATE SKIP LOCKED LIMIT 1
                   )
                   UPDATE automation_tasks AS task SET status='running',worker_id=%s,claim_token=%s,
                       attempts=attempts+1,claimed_at=now(),lease_until=now()+(%s * interval '1 second')
                   FROM next_task WHERE task.id=next_task.id
                   RETURNING task.id::text,task.source_row,task.payload,task.claim_token""",
                (batch_id, worker_id, token, lease_seconds),
            ).fetchone()
            if row:
                connection.execute(
                    "INSERT INTO automation_task_events(task_id,event,worker_id) VALUES (%s,'claimed',%s)",
                    (row["id"], worker_id),
                )
            return dict(row) if row else None

    def heartbeat(self, task_id: str, claim_token: str, lease_seconds: int = LEASE_SECONDS) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """UPDATE automation_tasks SET lease_until=now()+(%s * interval '1 second')
                   WHERE id=%s AND status='running' AND claim_token=%s RETURNING id""",
                (lease_seconds, task_id, claim_token),
            ).fetchone()
            return bool(row)

    def finish(self, task_id: str, claim_token: str, status: str, result: dict[str, Any], error: str = "") -> bool:
        if status not in {"completed", "skipped", "failed", "review"}:
            raise ValueError(f"无效任务状态：{status}")
        from psycopg.types.json import Jsonb

        with self._connect() as connection:
            if status == "failed":
                row = connection.execute(
                    """UPDATE automation_tasks SET status='pending',result='{}'::jsonb,last_error=%s,
                       completed_at=NULL,lease_until=NULL,claim_token=NULL
                       WHERE id=%s AND status IN ('running','review') AND claim_token=%s RETURNING worker_id""",
                    (error, task_id, claim_token),
                ).fetchone()
            else:
                row = connection.execute(
                    """UPDATE automation_tasks SET status=%s,result=%s,last_error=%s,completed_at=now(),lease_until=NULL
                       WHERE id=%s AND status IN ('running','review') AND claim_token=%s RETURNING worker_id""",
                    (status, Jsonb(result), error, task_id, claim_token),
                ).fetchone()
            if row:
                connection.execute(
                    "INSERT INTO automation_task_events(task_id,event,worker_id,details) VALUES (%s,%s,%s,%s)",
                    (task_id, status, row["worker_id"], Jsonb({"error": error})),
                )
            return bool(row)

    def stats(self, batch_id: str = "") -> dict[str, int]:
        query = "SELECT status,count(*) AS count FROM automation_tasks"
        params: tuple[Any, ...] = ()
        if batch_id:
            query += " WHERE batch_id=%s"
            params = (batch_id,)
        query += " GROUP BY status"
        result = {key: 0 for key in ("pending", "running", "completed", "skipped", "failed", "review")}
        with self._connect() as connection:
            for row in connection.execute(query, params):
                result[row["status"]] = row["count"]
        return result

    def export_rows(self, batch_id: str = "", status: str = "") -> list[dict[str, Any]]:
        conditions: list[str] = []
        params: list[Any] = []
        if batch_id:
            conditions.append("task.batch_id=%s")
            params.append(batch_id)
        if status:
            conditions.append("task.status=%s")
            params.append(status)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        query = f"""SELECT batch.name AS batch_name,task.source_row,task.payload,task.result,task.status,
                    COALESCE(worker.name,'') AS worker_name,task.attempts,task.claimed_at,task.completed_at,task.last_error
                    FROM automation_tasks task JOIN automation_batches batch ON batch.id=task.batch_id
                    LEFT JOIN automation_workers worker ON worker.id=task.worker_id{where}
                    ORDER BY batch.created_at,task.source_row"""
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(query, params)]

    def requeue_review(self, batch_id: str) -> int:
        with self._connect() as connection:
            result = connection.execute(
                """UPDATE automation_tasks SET status='pending',worker_id=NULL,claim_token=NULL,lease_until=NULL
                   WHERE batch_id=%s AND status='review'""",
                (batch_id,),
            )
            return result.rowcount


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class PairingManager:
    code: str = ""
    expires_at: float = 0.0

    def create(self, lifetime_seconds: int = 300) -> str:
        self.code = f"{secrets.randbelow(1_000_000):06d}"
        self.expires_at = time.time() + lifetime_seconds
        return self.code

    def consume(self, code: str) -> bool:
        valid = bool(self.code and time.time() <= self.expires_at and hmac.compare_digest(self.code, str(code)))
        if valid:
            self.code = ""
            self.expires_at = 0
        return valid


class _CoordinatorServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        store: Any,
        pairing: PairingManager,
        admin_token: str,
        data_dir: Path,
    ) -> None:
        super().__init__(address, _CoordinatorHandler)
        self.store = store
        self.pairing = pairing
        self.admin_token = admin_token
        self.projects_dir = data_dir / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)


class _CoordinatorHandler(BaseHTTPRequestHandler):
    server: _CoordinatorServer

    def log_message(self, _format: str, *_args: Any) -> None:
        return

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 200 * 1024 * 1024:
            raise CollaborationError("请求内容超过限制")
        return json.loads(self.rfile.read(length) or b"{}")

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized_worker(self) -> str:
        worker_id = self.headers.get("X-Worker-Id", "")
        authorization = self.headers.get("Authorization", "")
        token = authorization[7:] if authorization.startswith("Bearer ") else ""
        if not worker_id or not token or not self.server.store.authenticate(worker_id, token):
            raise PermissionError("执行电脑未授权或密钥无效")
        return worker_id

    def _authorize_admin(self) -> None:
        if self.client_address[0] not in {"127.0.0.1", "::1"}:
            raise PermissionError("管理接口仅允许主电脑本机访问")
        if not hmac.compare_digest(self.headers.get("X-Admin-Token", ""), self.server.admin_token):
            raise PermissionError("主电脑管理密钥无效")

    def do_GET(self) -> None:
        try:
            if self.path == "/health":
                self._send(
                    200,
                    {
                        "ok": True,
                        "service": "桌面流程协同服务",
                        "max_workers": self.server.store.get_max_workers(),
                    },
                )
                return
            if self.path == "/admin/workers":
                self._authorize_admin()
                self._send(200, {"ok": True, "workers": self.server.store.list_workers()})
                return
            if self.path == "/projects":
                self._authorized_worker()
                projects = []
                for manifest in self.server.projects_dir.glob("*.json"):
                    try:
                        projects.append(json.loads(manifest.read_text(encoding="utf-8")))
                    except (OSError, json.JSONDecodeError):
                        continue
                self._send(200, {"ok": True, "projects": projects})
                return
            if self.path.startswith("/project?"):
                self._authorized_worker()
                project_id = self.path.partition("id=")[2]
                if not project_id or not project_id.replace("-", "").isalnum():
                    raise CollaborationError("项目编号无效")
                package = self.server.projects_dir / f"{project_id}.zip"
                manifest = self.server.projects_dir / f"{project_id}.json"
                if not package.exists() or not manifest.exists():
                    raise CollaborationError("协同项目不存在")
                metadata = json.loads(manifest.read_text(encoding="utf-8"))
                self._send(
                    200,
                    {"ok": True, "project": metadata, "archive": base64.b64encode(package.read_bytes()).decode("ascii")},
                )
                return
            worker_id = self._authorized_worker()
            if self.path.startswith("/stats"):
                batch_id = self.path.partition("batch_id=")[2]
                self._send(200, {"ok": True, "worker_id": worker_id, "stats": self.server.store.stats(batch_id)})
                return
            self._send(404, {"ok": False, "error": "接口不存在"})
        except PermissionError as exc:
            self._send(401, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send(400, {"ok": False, "error": str(exc)})

    def do_POST(self) -> None:
        try:
            body = self._body()
            if self.path == "/pair":
                if not self.server.pairing.consume(str(body.get("code", ""))):
                    raise PermissionError("配对码无效或已过期")
                token = secrets.token_urlsafe(32)
                worker_id = self.server.store.register_worker(str(body.get("name", "副电脑")), _token_hash(token))
                self._send(200, {"ok": True, "worker_id": worker_id, "token": token})
                return
            if self.path == "/admin/pairing-code":
                self._authorize_admin()
                self._send(200, {"ok": True, "code": self.server.pairing.create()})
                return
            if self.path == "/admin/main-worker":
                self._authorize_admin()
                token = secrets.token_urlsafe(32)
                worker_id = self.server.store.register_worker(
                    str(body.get("name", socket.gethostname())), _token_hash(token), role="main"
                )
                self._send(200, {"ok": True, "worker_id": worker_id, "token": token})
                return
            if self.path == "/admin/worker-enabled":
                self._authorize_admin()
                accepted = self.server.store.set_worker_enabled(str(body.get("worker_id", "")), bool(body.get("enabled")))
                if not accepted:
                    raise CollaborationError("执行电脑不存在")
                self._send(200, {"ok": True})
                return
            if self.path == "/admin/max-workers":
                self._authorize_admin()
                limit = self.server.store.set_max_workers(body.get("max_workers"))
                self._send(200, {"ok": True, "max_workers": limit})
                return
            if self.path == "/admin/publish-project":
                self._authorize_admin()
                project_id = str(body.get("project_id", "")).strip()
                if not project_id or not project_id.replace("-", "").isalnum():
                    raise CollaborationError("项目编号无效")
                archive = base64.b64decode(str(body.get("archive", "")), validate=True)
                digest = hashlib.sha256(archive).hexdigest()
                expected = str(body.get("package_hash", ""))
                if expected and not hmac.compare_digest(digest, expected):
                    raise CollaborationError("项目包校验失败")
                package_path = self.server.projects_dir / f"{project_id}.zip"
                package_path.write_bytes(archive)
                metadata = {
                    "id": project_id,
                    "name": str(body.get("name", "未命名流程")),
                    "workflow_hash": str(body.get("workflow_hash", "")),
                    "package_hash": digest,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                (self.server.projects_dir / f"{project_id}.json").write_text(
                    json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                self._send(200, {"ok": True, "project": metadata})
                return
            worker_id = self._authorized_worker()
            if self.path == "/claim":
                task = self.server.store.claim(
                    str(body.get("batch_id", "")), worker_id, str(body.get("workflow_hash", ""))
                )
                self._send(200, {"ok": True, "task": task})
                return
            if self.path in {"/heartbeat", "/finish"}:
                if self.path == "/heartbeat":
                    accepted = self.server.store.heartbeat(str(body.get("task_id", "")), str(body.get("claim_token", "")))
                else:
                    accepted = self.server.store.finish(
                        str(body.get("task_id", "")),
                        str(body.get("claim_token", "")),
                        str(body.get("status", "")),
                        dict(body.get("result", {})),
                        str(body.get("error", "")),
                    )
                if not accepted:
                    raise CollaborationError("任务领取令牌已失效")
                self._send(200, {"ok": True})
                return
            self._send(404, {"ok": False, "error": "接口不存在"})
        except PermissionError as exc:
            self._send(401, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send(400, {"ok": False, "error": str(exc)})


def certificate_fingerprint(certificate: Path) -> str:
    der = ssl.PEM_cert_to_DER_cert(certificate.read_text(encoding="ascii"))
    return hashlib.sha256(der).hexdigest()


def ensure_tls_certificate(directory: str | Path, hostname: str) -> tuple[Path, Path, str]:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    certificate = directory / "coordinator.crt"
    private_key = directory / "coordinator.key"
    if certificate.exists() != private_key.exists():
        raise CollaborationError("协同证书或私钥缺失，请恢复原配对证书和私钥")
    if not certificate.exists():
        try:
            from cryptography import x509
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
            from cryptography.x509.oid import NameOID
        except ImportError as exc:
            raise CollaborationError("加密组件未安装，请重新运行安装程序") from exc
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
        now = datetime.now(timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
            .sign(key, hashes.SHA256())
        )
        private_key.write_bytes(
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        )
        certificate.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return certificate, private_key, certificate_fingerprint(certificate)


class DiscoveryResponder(threading.Thread):
    def __init__(self, service_name: str, port: int, fingerprint: str) -> None:
        super().__init__(daemon=True)
        self.service_name = service_name
        self.port = port
        self.fingerprint = fingerprint
        self.stop_event = threading.Event()
        self.socket: socket.socket | None = None

    def run(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket = sock
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", DISCOVERY_PORT))
        sock.settimeout(0.5)
        while not self.stop_event.is_set():
            try:
                data, address = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            if data.decode("utf-8", errors="ignore") == DISCOVERY_MAGIC:
                payload = json.dumps(
                    {
                        "service": DISCOVERY_MAGIC,
                        "name": self.service_name,
                        "host": socket.gethostname(),
                        "port": self.port,
                        "fingerprint": self.fingerprint,
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                sock.sendto(payload, address)
        sock.close()

    def stop(self) -> None:
        self.stop_event.set()
        if self.socket:
            self.socket.close()


def discover_coordinators(timeout: float = 2.0) -> list[dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.2)
        sock.bind(("", 0))
        sock.sendto(DISCOVERY_MAGIC.encode("utf-8"), ("255.255.255.255", DISCOVERY_PORT))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, address = sock.recvfrom(4096)
            except socket.timeout:
                continue
            try:
                item = json.loads(data)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if item.get("service") == DISCOVERY_MAGIC:
                item["address"] = address[0]
                results[f"{address[0]}:{item.get('port')}"] = item
    finally:
        sock.close()
    return list(results.values())


class Coordinator:
    def __init__(
        self,
        store: Any,
        data_dir: str | Path,
        port: int = SERVICE_PORT,
        service_name: str = "主电脑",
        admin_token: str = "",
    ) -> None:
        self.store = store
        self.data_dir = Path(data_dir)
        self.port = port
        self.service_name = service_name
        self.admin_token = admin_token or secrets.token_urlsafe(32)
        self.pairing = PairingManager()
        self.httpd: _CoordinatorServer | None = None
        self.http_thread: threading.Thread | None = None
        self.discovery: DiscoveryResponder | None = None
        self.fingerprint = ""

    def start(self, host: str = "0.0.0.0", tls: bool = True) -> None:
        self.store.initialize()
        self.httpd = _CoordinatorServer(
            (host, self.port), self.store, self.pairing, self.admin_token, self.data_dir
        )
        self.port = int(self.httpd.server_address[1])
        if tls:
            certificate, key, self.fingerprint = ensure_tls_certificate(self.data_dir, socket.gethostname())
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certificate, key)
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.http_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.http_thread.start()
        self.discovery = DiscoveryResponder(self.service_name, self.port, self.fingerprint)
        self.discovery.start()

    def new_pairing_code(self) -> str:
        return self.pairing.create()

    def stop(self) -> None:
        if self.discovery:
            self.discovery.stop()
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()


class CoordinatorClient:
    def __init__(
        self,
        host: str,
        port: int = SERVICE_PORT,
        fingerprint: str = "",
        worker_id: str = "",
        token: str = "",
        admin_token: str = "",
        outbox_path: str | Path | None = None,
        tls: bool = True,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.fingerprint = fingerprint.lower().replace(":", "")
        self.worker_id = worker_id
        self.token = token
        self.admin_token = admin_token
        self.outbox_path = Path(outbox_path) if outbox_path else None
        self.tls = tls

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        authenticated: bool = True,
        admin: bool = False,
    ) -> dict[str, Any]:
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if admin:
            headers["X-Admin-Token"] = self.admin_token
        elif authenticated:
            headers.update({"X-Worker-Id": self.worker_id, "Authorization": f"Bearer {self.token}"})
        if self.tls:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            connection: http.client.HTTPConnection = http.client.HTTPSConnection(self.host, self.port, context=context, timeout=10)
        else:
            connection = http.client.HTTPConnection(self.host, self.port, timeout=10)
        try:
            if self.tls:
                connection.connect()
                certificate = connection.sock.getpeercert(binary_form=True)
                actual = hashlib.sha256(certificate).hexdigest()
                if self.fingerprint and not hmac.compare_digest(actual, self.fingerprint):
                    raise CollaborationError("主电脑证书指纹不匹配，连接可能不安全")
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = json.loads(response.read() or b"{}")
        except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
            raise CollaborationError(f"无法连接主电脑：{exc}") from exc
        finally:
            connection.close()
        if path == "/finish" and data.get("error") == "任务领取令牌已失效":
            raise ClaimExpired("任务领取令牌已失效")
        if response.status >= 400 or not data.get("ok"):
            raise CollaborationError(str(data.get("error", f"协同服务返回错误 {response.status}")))
        return data

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health", authenticated=False)

    def pair(self, code: str, computer_name: str) -> tuple[str, str]:
        data = self._request("POST", "/pair", {"code": code, "name": computer_name}, authenticated=False)
        self.worker_id, self.token = data["worker_id"], data["token"]
        return self.worker_id, self.token

    def claim(self, batch_id: str, fingerprint: str) -> dict[str, Any] | None:
        self.flush_outbox()
        return self._request("POST", "/claim", {"batch_id": batch_id, "workflow_hash": fingerprint})["task"]

    def heartbeat(self, task_id: str, claim_token: str) -> None:
        self._request("POST", "/heartbeat", {"task_id": task_id, "claim_token": claim_token})

    def finish(self, task_id: str, claim_token: str, status: str, result: dict[str, Any], error: str = "") -> None:
        payload = {"task_id": task_id, "claim_token": claim_token, "status": status, "result": result, "error": error}
        try:
            self._request("POST", "/finish", payload)
        except CollaborationError as exc:
            if not self.outbox_path:
                raise
            payload["_server"] = self.fingerprint or self.host
            self.outbox_path.parent.mkdir(parents=True, exist_ok=True)
            with self.outbox_path.open("a", encoding="utf-8") as handle:
                handle.write(protect_secret(json.dumps(payload, ensure_ascii=False)) + "\n")
            if isinstance(exc, ClaimExpired):
                raise

    def flush_outbox(self) -> int:
        if not self.outbox_path or not self.outbox_path.exists():
            return 0
        lines = self.outbox_path.read_text(encoding="utf-8").splitlines()
        remaining: list[str] = []
        sent = 0
        for index, line in enumerate(lines):
            try:
                payload = json.loads(unprotect_secret(line))
            except (ValueError, OSError, CollaborationError):
                remaining.append(line)
                continue
            if not isinstance(payload, dict):
                remaining.append(line)
                continue
            origin = payload.pop("_server", "")
            if origin and origin != (self.fingerprint or self.host):
                remaining.append(line)
                continue
            try:
                self._request("POST", "/finish", payload)
                sent += 1
            except ClaimExpired:
                remaining.append(line)
            except CollaborationError:
                remaining.extend(lines[index:])
                break
        if not sent:
            return 0
        if remaining:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.outbox_path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write("\n".join(remaining) + "\n")
            temporary.replace(self.outbox_path)
        else:
            self.outbox_path.unlink(missing_ok=True)
        return sent

    def stats(self, batch_id: str = "") -> dict[str, int]:
        suffix = f"?batch_id={batch_id}" if batch_id else ""
        return self._request("GET", f"/stats{suffix}")["stats"]

    def new_pairing_code(self) -> str:
        return self._request("POST", "/admin/pairing-code", {}, authenticated=False, admin=True)["code"]

    def create_main_worker(self, name: str) -> tuple[str, str]:
        data = self._request(
            "POST", "/admin/main-worker", {"name": name}, authenticated=False, admin=True
        )
        self.worker_id, self.token = data["worker_id"], data["token"]
        return self.worker_id, self.token

    def list_workers(self) -> list[dict[str, Any]]:
        return self._request("GET", "/admin/workers", authenticated=False, admin=True)["workers"]

    def set_worker_enabled(self, worker_id: str, enabled: bool) -> None:
        self._request(
            "POST",
            "/admin/worker-enabled",
            {"worker_id": worker_id, "enabled": enabled},
            authenticated=False,
            admin=True,
        )

    def set_max_workers(self, value: int) -> int:
        return int(
            self._request(
                "POST",
                "/admin/max-workers",
                {"max_workers": value},
                authenticated=False,
                admin=True,
            )["max_workers"]
        )

    def publish_project(self, project_id: str, name: str, fingerprint: str, package: str | Path) -> dict[str, Any]:
        archive = Path(package).read_bytes()
        return self._request(
            "POST",
            "/admin/publish-project",
            {
                "project_id": project_id,
                "name": name,
                "workflow_hash": fingerprint,
                "package_hash": hashlib.sha256(archive).hexdigest(),
                "archive": base64.b64encode(archive).decode("ascii"),
            },
            authenticated=False,
            admin=True,
        )["project"]

    def list_projects(self) -> list[dict[str, Any]]:
        return self._request("GET", "/projects")["projects"]

    def download_project(self, project_id: str, target: str | Path) -> tuple[Path, dict[str, Any]]:
        data = self._request("GET", f"/project?id={project_id}")
        archive = base64.b64decode(data["archive"], validate=True)
        expected = str(data["project"].get("package_hash", ""))
        if expected and not hmac.compare_digest(hashlib.sha256(archive).hexdigest(), expected):
            raise CollaborationError("下载的项目包校验失败")
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(archive)
        return target, data["project"]


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


@lru_cache(maxsize=1)
def _credential_cipher():
    from cryptography.fernet import Fernet

    try:
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring
        else:
            from keyring.backends.SecretService import Keyring
        ring = Keyring()
        service, name = "DesktopFlowWorkshop", "local-storage-v1"
        key = ring.get_password(service, name)
        if key is None:
            key = Fernet.generate_key().decode("ascii")
            ring.set_password(service, name, key)
            if ring.get_password(service, name) != key:
                raise RuntimeError("密钥保存失败")
        return Fernet(key.encode("ascii"))
    except Exception as exc:
        raise CollaborationError("无法使用系统密钥库，请解锁 macOS 钥匙串或 Linux 登录密钥环后重试。") from exc


def check_credential_store() -> None:
    if sys.platform != "win32":
        _credential_cipher()


def protect_secret(value: str) -> str:
    if not value:
        return ""
    if sys.platform != "win32":
        return "vault:" + _credential_cipher().encrypt(value.encode("utf-8")).decode("ascii")
    raw = value.encode("utf-8")
    buffer = ctypes.create_string_buffer(raw)
    input_blob = _DataBlob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    output_blob = _DataBlob()
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(input_blob), "DesktopFlow", None, None, None, 0, ctypes.byref(output_blob)
    ):
        raise ctypes.WinError()
    try:
        protected = ctypes.string_at(output_blob.pbData, output_blob.cbData)
        return base64.b64encode(protected).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(output_blob.pbData)


def unprotect_secret(value: str) -> str:
    if not value:
        return ""
    if value.startswith("plain:"):
        return base64.b64decode(value[6:]).decode("utf-8")
    if sys.platform != "win32":
        if not value.startswith("vault:"):
            raise CollaborationError("请使用本机账户配对，不能复制其他电脑的凭据。")
        from cryptography.fernet import InvalidToken
        try:
            return _credential_cipher().decrypt(value[6:].encode("ascii")).decode("utf-8")
        except InvalidToken:
            raise CollaborationError("当前系统密钥无法读取原配对信息。") from None
    protected = base64.b64decode(value)
    buffer = ctypes.create_string_buffer(protected)
    input_blob = _DataBlob(len(protected), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    output_blob = _DataBlob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(input_blob), None, None, None, None, 0, ctypes.byref(output_blob)
    ):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData).decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(output_blob.pbData)
