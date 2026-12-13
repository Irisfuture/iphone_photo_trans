"""CSV / SQLite 记录、批次报告与断点状态。"""

import csv
import json
import logging
import os
import sqlite3
from dataclasses import asdict
from datetime import datetime
from typing import Dict, List, Optional

from .models import BatchResult, DeviceInfo, PlannedFile, TransferSummary
from .util import (
    ensure_directory,
    format_bytes,
    format_datetime,
    format_datetime_utc,
    write_json_atomic,
)

logger = logging.getLogger(__name__)

CSV_FIELDS = [
    ("run_id", "任务ID"),
    ("batch_id", "批次"),
    ("album", "相册"),
    ("device_name", "设备名称"),
    ("device_model", "设备型号"),
    ("ios_version", "iOS版本"),
    ("serial_tail", "UDID后6位"),
    ("asset_uuid", "照片UUID"),
    ("filename", "原始文件名"),
    ("stored_filename", "保存文件名"),
    ("capture_time_local", "拍摄时间(本地)"),
    ("capture_time_utc", "拍摄时间(UTC)"),
    ("device_file_time", "设备文件时间"),
    ("latitude", "纬度"),
    ("longitude", "经度"),
    ("altitude", "海拔(m)"),
    ("size_bytes", "大小(字节)"),
    ("size_mb", "大小(MB)"),
    ("media_type", "类型"),
    ("is_live_photo", "是否Live Photo"),
    ("live_mov_skipped", "MOV已跳过"),
    ("source_path", "存储来源"),
    ("dest_path", "目标路径"),
    ("time_source", "时间来源"),
    ("gps_source", "地点来源"),
    ("sha256", "SHA256(可选)"),
    ("status", "状态"),
    ("batch_verified", "批次校验"),
    ("transferred_at", "传输时间"),
    ("note", "备注"),
    ("phash", "感知哈希(阶段二)"),
    ("duplicate_flag", "重复标记(阶段二)"),
    ("similar_group", "相似组(阶段二)"),
    ("ai_description", "AI描述(阶段二)"),
    ("cloud_url", "云盘URL(阶段二)"),
]

STATUS_TEXT = {
    "transferred": "已传输",
    "skipped_existing": "已存在跳过",
    "failed": "失败",
    "missing": "源文件缺失",
    "icloud_missing": "仅iCloud未传输",
    "pending": "待处理",
    "cancelled": "已取消",
}


class RecordStore:
    def __init__(
        self,
        target_root: str,
        run_id: str,
        device_info: DeviceInfo,
        album: str,
        date_start: str = "",
        date_end: str = "",
        resume: bool = False,
    ):
        self.target_root = os.path.abspath(target_root)
        self.run_id = run_id
        self.device_info = device_info
        self.album = album
        self.date_start = date_start
        self.date_end = date_end
        self.resume = resume

        self.records_dir = ensure_directory(os.path.join(self.target_root, "_records"))
        self.batch_dir = ensure_directory(
            os.path.join(self.records_dir, "batches", run_id)
        )
        self.manifest_dir = ensure_directory(
            os.path.join(self.records_dir, "manifests", run_id)
        )
        self.log_dir = ensure_directory(os.path.join(self.records_dir, "logs"))
        self.index_csv_path = os.path.join(self.records_dir, "index.csv")
        self.db_path = os.path.join(self.records_dir, "index.sqlite")
        self.state_path = os.path.join(self.records_dir, "transfer_state.json")

        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.DatabaseError:
            pass
        self._init_db()
        self._start_run()

    # ------------------------------------------------------------------
    # 数据库
    # ------------------------------------------------------------------
    def _init_db(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                started_at TEXT,
                finished_at TEXT,
                target_root TEXT,
                album TEXT,
                date_start TEXT,
                date_end TEXT,
                status TEXT,
                device_name TEXT,
                device_model TEXT,
                ios_version TEXT,
                device_udid TEXT
            );

            CREATE TABLE IF NOT EXISTS batches (
                run_id TEXT,
                batch_id TEXT,
                index_no INTEGER,
                album TEXT,
                planned_count INTEGER,
                planned_bytes INTEGER,
                actual_count INTEGER,
                actual_bytes INTEGER,
                passed INTEGER,
                started_at TEXT,
                finished_at TEXT,
                manifest_path TEXT,
                report_path TEXT,
                PRIMARY KEY (run_id, batch_id)
            );

            CREATE TABLE IF NOT EXISTS photos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT,
                batch_id TEXT,
                album TEXT,
                device_name TEXT,
                device_model TEXT,
                ios_version TEXT,
                serial_tail TEXT,
                asset_uuid TEXT,
                filename TEXT,
                stored_filename TEXT,
                capture_time_local TEXT,
                capture_time_utc TEXT,
                device_file_time TEXT,
                latitude REAL,
                longitude REAL,
                altitude REAL,
                size_bytes INTEGER,
                size_mb REAL,
                media_type TEXT,
                is_live_photo TEXT,
                live_mov_skipped TEXT,
                source_path TEXT,
                dest_path TEXT,
                time_source TEXT,
                gps_source TEXT,
                sha256 TEXT,
                status TEXT,
                batch_verified TEXT,
                transferred_at TEXT,
                note TEXT,
                phash TEXT,
                duplicate_flag TEXT,
                similar_group TEXT,
                ai_description TEXT,
                cloud_url TEXT,
                UNIQUE(run_id, asset_uuid)
            );

            CREATE INDEX IF NOT EXISTS idx_photos_run ON photos(run_id);
            CREATE INDEX IF NOT EXISTS idx_photos_batch ON photos(run_id, batch_id);
            CREATE INDEX IF NOT EXISTS idx_photos_status ON photos(run_id, status);
            """
        )
        self.conn.commit()

    def _start_run(self) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """
            INSERT INTO runs (run_id, started_at, target_root, album, date_start,
                              date_end, status, device_name, device_model,
                              ios_version, device_udid)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                target_root=excluded.target_root,
                album=excluded.album,
                date_start=excluded.date_start,
                date_end=excluded.date_end,
                device_name=excluded.device_name,
                device_model=excluded.device_model,
                ios_version=excluded.ios_version,
                device_udid=excluded.device_udid
            """,
            (
                self.run_id,
                now,
                self.target_root,
                self.album,
                self.date_start,
                self.date_end,
                "running",
                self.device_info.name,
                self.device_info.product_type,
                self.device_info.product_version,
                self.device_info.udid,
            ),
        )
        self.conn.commit()

    def start_batch(self, batch_id: str, index: int) -> None:
        self.conn.execute(
            """
            INSERT INTO batches (run_id, batch_id, index_no, album, started_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(run_id, batch_id) DO UPDATE SET
                index_no=excluded.index_no,
                started_at=excluded.started_at
            """,
            (
                self.run_id,
                batch_id,
                index,
                self.album,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        self.conn.commit()

    def write_batch(self, batch: BatchResult) -> None:
        validation = batch.validation
        verified_text = "通过" if validation and validation.passed else "失败"
        transferred_at = format_datetime(datetime.now())

        records = []
        for file in batch.files:
            record = self._build_record(
                file, verified_text, transferred_at, batch.batch_id
            )
            records.append(record)
            self._upsert_photo(record)
        self.conn.commit()

        self._write_batch_csv(batch, records)
        manifest_path = self._write_manifest(batch)
        report_path = self._write_report(batch)
        batch.manifest_path = manifest_path
        batch.report_path = report_path

        self.conn.execute(
            """
            UPDATE batches SET
                planned_count=?, planned_bytes=?, actual_count=?,
                actual_bytes=?, passed=?, finished_at=?, manifest_path=?,
                report_path=?
            WHERE run_id=? AND batch_id=?
            """,
            (
                validation.planned_count if validation else 0,
                validation.planned_bytes if validation else 0,
                validation.actual_count if validation else 0,
                validation.actual_bytes if validation else 0,
                1 if validation and validation.passed else 0,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                manifest_path,
                report_path,
                self.run_id,
                batch.batch_id,
            ),
        )
        self.conn.commit()

    def write_icloud_only(self, assets, note: str = "仅 iCloud，未下载到手机") -> str:
        """记录仅存在于 iCloud、本次未传输的照片（不参与批次校验）。"""
        if not assets:
            return ""
        records = []
        for asset in assets:
            file = PlannedFile(
                asset=asset,
                dest_path="",
                source_size=int(asset.db_size or 0),
                status="icloud_missing",
                error=note,
            )
            record = self._build_record(file, "不适用", "", "icloud_only")
            record["batch_id"] = "icloud_only"
            self._upsert_photo(record)
            records.append(record)
        self.conn.commit()
        path = os.path.join(self.batch_dir, "icloud_only.csv")
        _write_csv(path, records)
        return path

    def _build_record(
        self,
        file: PlannedFile,
        verified_text: str,
        transferred_at: str,
        batch_id: str,
    ) -> Dict:
        asset = file.asset
        stored_name = os.path.basename(file.dest_path)
        size_bytes = int(file.dest_size or file.source_size or 0)
        note = file.error or ""
        return {
            "run_id": self.run_id,
            "batch_id": batch_id,
            "album": self.album,
            "device_name": self.device_info.name,
            "device_model": self.device_info.product_type,
            "ios_version": self.device_info.product_version,
            "serial_tail": self.device_info.short_udid,
            "asset_uuid": asset.asset_id,
            "filename": asset.filename,
            "stored_filename": stored_name,
            "capture_time_local": format_datetime(asset.capture_local),
            "capture_time_utc": format_datetime_utc(asset.capture_utc),
            "device_file_time": file.device_mtime,
            "latitude": asset.latitude,
            "longitude": asset.longitude,
            "altitude": asset.altitude,
            "size_bytes": size_bytes,
            "size_mb": round(size_bytes / (1024.0 * 1024.0), 3) if size_bytes else 0,
            "media_type": asset.media_type,
            "is_live_photo": "是" if asset.is_live else "",
            "live_mov_skipped": "是" if asset.is_live else "",
            "source_path": asset.source_path,
            "dest_path": file.dest_path,
            "time_source": asset.time_source,
            "gps_source": asset.gps_source,
            "sha256": file.sha256,
            "status": STATUS_TEXT.get(file.status, file.status),
            "raw_status": file.status,
            "batch_verified": verified_text,
            "transferred_at": transferred_at if file.status == "transferred" else "",
            "note": note,
            "phash": "",
            "duplicate_flag": "",
            "similar_group": "",
            "ai_description": "",
            "cloud_url": "",
        }

    def _upsert_photo(self, record: Dict) -> None:
        columns = [
            "run_id", "batch_id", "album", "device_name", "device_model",
            "ios_version", "serial_tail", "asset_uuid", "filename",
            "stored_filename", "capture_time_local", "capture_time_utc",
            "device_file_time", "latitude", "longitude", "altitude",
            "size_bytes", "size_mb", "media_type", "is_live_photo",
            "live_mov_skipped", "source_path", "dest_path", "time_source",
            "gps_source", "sha256", "status", "batch_verified",
            "transferred_at", "note", "phash", "duplicate_flag",
            "similar_group", "ai_description", "cloud_url",
        ]
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join("%s=excluded.%s" % (col, col) for col in columns if col not in ("run_id", "asset_uuid"))
        sql = (
            "INSERT INTO photos (%s) VALUES (%s) "
            "ON CONFLICT(run_id, asset_uuid) DO UPDATE SET %s"
            % (", ".join(columns), placeholders, updates)
        )
        values = [record.get(col) for col in columns]
        self.conn.execute(sql, values)

    def _write_batch_csv(self, batch: BatchResult, records: List[Dict]) -> None:
        batch_id = batch.batch_id
        for record in records:
            record["batch_id"] = batch_id
        path = os.path.join(self.batch_dir, batch_id + ".csv")
        _write_csv(path, records)

    def _write_manifest(self, batch: BatchResult) -> str:
        path = os.path.join(self.manifest_dir, batch.batch_id + ".json")
        data = {
            "run_id": self.run_id,
            "batch_id": batch.batch_id,
            "index": batch.index,
            "album": self.album,
            "started_at": format_datetime(batch.started_at),
            "finished_at": format_datetime(batch.finished_at),
            "validation": asdict(batch.validation) if batch.validation else None,
            "files": [
                {
                    "asset_uuid": file.asset.asset_id,
                    "filename": file.asset.filename,
                    "source_path": file.asset.source_path,
                    "dest_path": file.dest_path,
                    "source_size": file.source_size,
                    "dest_size": file.dest_size,
                    "status": file.status,
                    "sha256": file.sha256,
                    "error": file.error,
                }
                for file in batch.files
            ],
        }
        write_json_atomic(path, data)
        return path

    def _write_report(self, batch: BatchResult) -> str:
        path = os.path.join(self.manifest_dir, batch.batch_id + "_report.txt")
        validation = batch.validation
        lines = [
            "批次校验报告",
            "=" * 40,
            "任务ID: %s" % self.run_id,
            "批次: %s" % batch.batch_id,
            "相册: %s" % self.album,
            "开始时间: %s" % format_datetime(batch.started_at),
            "结束时间: %s" % format_datetime(batch.finished_at),
            "",
            "计划文件数: %d" % (validation.planned_count if validation else 0),
            "实际文件数: %d" % (validation.actual_count if validation else 0),
            "计划总字节: %d (%s)" % (
                validation.planned_bytes if validation else 0,
                format_bytes(validation.planned_bytes if validation else 0),
            ),
            "实际总字节: %d (%s)" % (
                validation.actual_bytes if validation else 0,
                format_bytes(validation.actual_bytes if validation else 0),
            ),
            "校验结果: %s" % ("通过" if validation and validation.passed else "失败"),
            "失败文件数: %d" % (validation.failed_files if validation else 0),
            "",
        ]
        if validation and validation.missing_paths:
            lines.append("缺失/源文件异常:")
            lines.extend("  " + item for item in validation.missing_paths)
            lines.append("")
        if validation and validation.size_mismatch_paths:
            lines.append("大小不一致:")
            lines.extend("  " + item for item in validation.size_mismatch_paths)
            lines.append("")
        if validation and validation.note:
            lines.append("备注: " + validation.note)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        return path

    def finish_run(self, summary: TransferSummary) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            "UPDATE runs SET finished_at=?, status=? WHERE run_id=?",
            (now, summary.status, self.run_id),
        )
        self.conn.commit()
        try:
            self.write_global_csv()
        except Exception as exc:
            logger.warning("重新生成 index.csv 失败（可能文件正被 Excel 占用）: %s", exc)
        try:
            self.save_state(
                {
                    "run_id": self.run_id,
                    "target_root": self.target_root,
                    "album": self.album,
                    "date_start": self.date_start,
                    "date_end": self.date_end,
                    "status": summary.status,
                    "updated_at": now,
                    "planned_count": summary.planned_count,
                    "transferred_count": summary.transferred_count,
                    "failed_count": summary.failed_count,
                    "batches_total": summary.batches_total,
                    "batches_passed": summary.batches_passed,
                    "batches_failed": summary.batches_failed,
                }
            )
        except Exception as exc:
            logger.warning("保存断点状态失败: %s", exc)

    def write_global_csv(self) -> str:
        rows = self.conn.execute(
            "SELECT * FROM photos ORDER BY run_id, capture_time_local, filename"
        ).fetchall()
        records = [dict(row) for row in rows]
        _write_csv_atomic(self.index_csv_path, records)
        return self.index_csv_path

    def completed_asset_ids(self) -> set:
        rows = self.conn.execute(
            "SELECT asset_uuid FROM photos WHERE run_id=? AND batch_verified='通过' "
            "AND status IN (?, ?)",
            (self.run_id, "已传输", "已存在跳过"),
        ).fetchall()
        return {str(row[0]) for row in rows}

    def close(self) -> None:
        try:
            self.conn.commit()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def save_state(self, data: Dict) -> None:
        write_json_atomic(self.state_path, data)

    @staticmethod
    def load_state(target_root: str) -> Optional[Dict]:
        path = os.path.join(os.path.abspath(target_root), "_records", "transfer_state.json")
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None


def _write_csv(path: str, records: List[Dict]) -> None:
    ensure_directory(os.path.dirname(path))
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[header for _, header in CSV_FIELDS],
            extrasaction="ignore",
            lineterminator="\n",
        )
        writer.writeheader()
        for record in records:
            writer.writerow({header: _csv_value(record.get(key, "")) for key, header in CSV_FIELDS})


def _write_csv_atomic(path: str, records: List[Dict]) -> None:
    folder = os.path.dirname(path) or "."
    ensure_directory(folder)
    temp = path + ".tmp"
    _write_csv(temp, records)
    os.replace(temp, path)


def _csv_value(value):
    if value is None:
        return ""
    return value
