"""按 50 张分批传输、轻量校验、断点状态。"""

import hashlib
import logging
import os
import threading
import time
from datetime import datetime
from typing import Callable, Dict, List, Optional

from .dcim import DcimIndex
from .errors import AfcError, DestinationSpaceError, TransferCancelled
from .exiftool import ExifTool
from .models import (
    Asset,
    BatchResult,
    BatchValidation,
    PlannedFile,
    SelectionResult,
    TransferOptions,
    TransferSummary,
)
from .planner import build_batches, destination_path
from .records import RecordStore
from .util import (
    ensure_directory,
    format_bytes,
    free_bytes,
    human_duration,
    unique_destination,
)

logger = logging.getLogger(__name__)

SPACE_RESERVE_BYTES = 512 * 1024 * 1024


class FileSource:
    def stat(self, path: str) -> Dict:
        raise NotImplementedError

    def exists(self, path: str) -> bool:
        try:
            self.stat(path)
            return True
        except Exception:
            return False

    def isdir(self, path: str) -> bool:
        try:
            return self.stat(path).get("st_ifmt") == "S_IFDIR"
        except Exception:
            return False

    def iter_file(self, path: str, chunk_size: int = 1024 * 1024):
        raise NotImplementedError


class AfcFileSource(FileSource):
    def __init__(self, afc):
        self.afc = afc

    def stat(self, path: str) -> Dict:
        return self.afc.stat(path)

    def iter_file(self, path: str, chunk_size: int = 1024 * 1024):
        return self.afc.iter_file(path, chunk_size=chunk_size)


class LocalFileSource(FileSource):
    """用于模拟传输/自测的本机目录源。"""

    def __init__(self, root: str):
        self.root = os.path.abspath(root)

    def _resolve(self, path: str) -> str:
        text = (path or "").replace("\\", "/").lstrip("/")
        full = os.path.abspath(os.path.join(self.root, text))
        if not (full == self.root or full.startswith(self.root + os.sep)):
            raise AfcError("模拟源路径越界: %s" % path)
        return full

    def stat(self, path: str) -> Dict:
        full = self._resolve(path)
        st = os.stat(full)
        return {
            "st_size": int(st.st_size),
            "st_mtime": datetime.fromtimestamp(st.st_mtime),
            "st_mtime_ns": int(st.st_mtime_ns),
            "st_ifmt": "S_IFDIR" if os.path.isdir(full) else "S_IFREG",
        }

    def iter_file(self, path: str, chunk_size: int = 1024 * 1024):
        full = self._resolve(path)
        with open(full, "rb") as f:
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                yield chunk


class TransferEngine:
    def __init__(
        self,
        source: FileSource,
        record_store: RecordStore,
        album_name: str,
        options: TransferOptions,
        selection: SelectionResult,
        cancel_event: Optional[threading.Event] = None,
        pause_event: Optional[threading.Event] = None,
        exiftool: Optional[ExifTool] = None,
        dcim_index: Optional[DcimIndex] = None,
        resume: bool = False,
        date_start_text: str = "",
        date_end_text: str = "",
    ):
        self.source = source
        self.records = record_store
        self.album_name = album_name
        self.options = options
        self.selection = selection
        self.assets: List[Asset] = list(selection.assets)
        self.cancel_event = cancel_event or threading.Event()
        self.pause_event = pause_event or threading.Event()
        self.exiftool = exiftool if exiftool is not None else ExifTool()
        self.dcim_index = dcim_index
        self.resume = resume
        self.date_start_text = date_start_text
        self.date_end_text = date_end_text

        self.on_progress: Optional[Callable[[Dict], None]] = None
        self.on_batch: Optional[Callable[[BatchResult], None]] = None
        self.on_log: Optional[Callable[[str], None]] = None

        if self.resume:
            completed = self.records.completed_asset_ids()
            if completed:
                self.assets = [
                    asset for asset in self.assets if asset.asset_id not in completed
                ]

        self._claimed_destinations = set()
        self._total_count = len(self.assets)
        self._processed_count = 0
        self._bytes_done = 0
        self._bytes_total = sum(int(asset.db_size or 0) for asset in self.assets)
        self._started_ts = 0.0
        self._destination_map = {}
        self._last_progress_ts = 0.0

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    def run(self) -> TransferSummary:
        try:
            return self._run()
        except Exception as exc:
            logger.exception("传输异常")
            summary = TransferSummary(
                run_id=self.records.run_id,
                album_name=self.album_name,
                target_root=self.options.target_root,
                planned_count=self._total_count,
                status="failed",
                error=str(exc),
                started_at=datetime.now(),
                finished_at=datetime.now(),
            )
            try:
                self.records.finish_run(summary)
            except Exception:
                pass
            raise

    def _run(self) -> TransferSummary:
        started = datetime.now()
        self._started_ts = time.time()
        summary = TransferSummary(
            run_id=self.records.run_id,
            album_name=self.album_name,
            target_root=self.options.target_root,
            planned_count=self._total_count,
            skipped_video_count=self.selection.skipped_video_count,
            started_at=started,
        )

        occupied = set()
        self._destination_map = {}
        for asset in self.assets:
            dest = destination_path(
                self.options.target_root,
                self.album_name,
                asset,
                occupied=occupied,
            )
            occupied.add(os.path.normcase(os.path.abspath(dest)))
            self._destination_map[asset.asset_id] = dest

        batches = build_batches(self.assets, self.options.batch_size)
        summary.batches_total = len(batches)
        if not batches:
            summary.status = "completed"
            summary.finished_at = datetime.now()
            self.records.finish_run(summary)
            self._emit_progress("done", message="没有需要传输的照片。")
            return summary

        self._log("开始传输：%d 张，%d 批，目标目录 %s" % (
            self._total_count, len(batches), self.options.target_root
        ))

        stop_after_batch = False
        for batch_index, batch_assets in enumerate(batches, start=1):
            if self.cancel_event.is_set():
                summary.status = "cancelled"
                break
            self._wait_if_paused()
            if self.cancel_event.is_set():
                summary.status = "cancelled"
                break

            batch_id = "batch_%04d" % batch_index
            batch = BatchResult(
                batch_id=batch_id,
                index=batch_index,
                started_at=datetime.now(),
            )
            self.records.start_batch(batch_id, batch_index)
            self._log("第 %d/%d 批开始（%d 张）" % (
                batch_index, len(batches), len(batch_assets)
            ))

            estimated_batch_bytes = sum(int(a.db_size or 0) for a in batch_assets)
            try:
                free = free_bytes(self.options.target_root)
                if free and free < estimated_batch_bytes + SPACE_RESERVE_BYTES:
                    raise DestinationSpaceError(
                        "目标磁盘空间不足：本批预计 %s，可用 %s"
                        % (format_bytes(estimated_batch_bytes), format_bytes(free))
                    )
            except DestinationSpaceError:
                raise
            except Exception:
                pass

            for offset, asset in enumerate(batch_assets, start=1):
                if self.cancel_event.is_set():
                    break
                self._wait_if_paused()
                if self.cancel_event.is_set():
                    break

                file = self._planned_file_for(asset)
                batch.files.append(file)
                self._emit_progress(
                    "file",
                    batch_index=batch_index,
                    batch_total=len(batches),
                    batch_done=offset,
                    batch_planned=len(batch_assets),
                    file=asset.filename,
                )
                self._process_file(file)
                self._processed_count += 1
                if file.ok:
                    self._bytes_done += int(file.dest_size or file.source_size or 0)
                self._emit_progress(
                    "file_done",
                    batch_index=batch_index,
                    batch_total=len(batches),
                    batch_done=offset,
                    batch_planned=len(batch_assets),
                    file=asset.filename,
                )

            cancelled = self.cancel_event.is_set()
            self._apply_exif_metadata(batch)
            validation = self._validate_batch(batch, cancelled=cancelled)
            batch.validation = validation
            batch.finished_at = datetime.now()
            self.records.write_batch(batch)
            summary.batches_passed += 1 if validation.passed else 0
            summary.batches_failed += 0 if validation.passed else 1
            summary.transferred_count += sum(1 for f in batch.files if f.status == "transferred")
            summary.skipped_existing_count += sum(1 for f in batch.files if f.status == "skipped_existing")
            summary.failed_count += sum(
                1 for f in batch.files if f.status in ("failed", "missing")
            )
            summary.missing_count += sum(1 for f in batch.files if f.status == "missing")
            summary.transferred_bytes += sum(
                int(f.dest_size or 0) for f in batch.files if f.ok
            )
            summary.planned_bytes += sum(int(f.source_size or 0) for f in batch.files)

            self._save_running_state(batch_index, len(batches), validation)
            if self.on_batch:
                self.on_batch(batch)

            if validation.passed:
                self._log("第 %d 批校验通过：%d 个文件，%s" % (
                    batch_index, validation.actual_count, format_bytes(validation.actual_bytes)
                ))
            else:
                self._log("第 %d 批校验失败：计划 %d 个/%s，实际 %d 个/%s" % (
                    batch_index, validation.planned_count,
                    format_bytes(validation.planned_bytes),
                    validation.actual_count, format_bytes(validation.actual_bytes),
                ), level="error")
                if self.options.fail_fast and not cancelled:
                    stop_after_batch = True

            if cancelled:
                summary.status = "cancelled"
                break
            if stop_after_batch:
                summary.status = "failed"
                break

        if summary.status == "completed" and not self.cancel_event.is_set():
            if summary.batches_failed:
                summary.status = "failed"
            elif self.pause_event.is_set():
                summary.status = "paused"
            else:
                summary.status = "completed"
        summary.finished_at = datetime.now()
        self.records.finish_run(summary)
        self._emit_progress("done", summary=summary)
        self._log("传输结束：%s，成功 %d，跳过已存在 %d，失败 %d，耗时 %s" % (
            summary.status,
            summary.transferred_count,
            summary.skipped_existing_count,
            summary.failed_count,
            human_duration(summary.elapsed_seconds),
        ))
        return summary

    # ------------------------------------------------------------------
    # 单文件
    # ------------------------------------------------------------------
    def _planned_file_for(self, asset: Asset) -> PlannedFile:
        dest = self._destination_map.get(asset.asset_id)
        if not dest:
            dest = destination_path(
                self.options.target_root, self.album_name, asset, occupied=None
            )
        return PlannedFile(asset=asset, dest_path=dest)

    def _process_file(self, file: PlannedFile) -> None:
        asset = file.asset
        source_path = self._resolve_source_path(asset)
        if not source_path:
            file.status = "missing"
            file.error = "源文件不存在（可能仅在 iCloud，需在手机上关闭“优化存储”或下载原片）"
            self._log("%s: %s" % (asset.filename, file.error), level="error")
            return
        asset.source_path = source_path

        try:
            info = self.source.stat(source_path)
        except Exception as exc:
            file.status = "missing"
            file.error = "无法读取源文件信息: %s" % exc
            self._log("%s: %s" % (asset.filename, file.error), level="error")
            return

        if info.get("st_ifmt") == "S_IFDIR":
            file.status = "missing"
            file.error = "源路径是文件夹"
            return

        source_size = int(info.get("st_size", 0) or 0)
        file.source_size = source_size
        mtime = info.get("st_mtime")
        if isinstance(mtime, datetime):
            file.device_mtime = mtime.strftime("%Y-%m-%d %H:%M:%S")
        if source_size <= 0:
            file.status = "failed"
            file.error = "源文件大小为 0 或不可读"
            self._log("%s: %s" % (asset.filename, file.error), level="error")
            return

        dest = file.dest_path
        if os.path.exists(dest):
            try:
                existing_size = os.path.getsize(dest)
            except OSError:
                existing_size = -1
            if existing_size == source_size:
                file.status = "skipped_existing"
                file.dest_size = existing_size
                self._claim(dest)
                self._log("%s: 目标已存在且大小一致，跳过" % asset.filename)
                return
            dest = unique_destination(
                os.path.dirname(dest),
                os.path.basename(dest),
                occupied=self._claimed_destinations,
                ignore_existing=False,
            )
            file.dest_path = dest
        self._claim(dest)

        last_error = ""
        for attempt in range(max(1, int(self.options.retries) + 1)):
            if self.cancel_event.is_set():
                file.status = "cancelled"
                file.error = "用户取消"
                self._cleanup_part(dest)
                return
            try:
                self._copy_stream(source_path, dest, file)
                file.status = "transferred"
                file.error = ""
                file.dest_size = os.path.getsize(dest)
                self._set_file_time(dest, asset)
                return
            except TransferCancelled:
                file.status = "cancelled"
                file.error = "用户取消"
                self._cleanup_part(dest)
                return
            except Exception as exc:
                last_error = str(exc)
                self._cleanup_part(dest)
                if attempt < self.options.retries:
                    self._log(
                        "%s: 第 %d 次复制失败，重试: %s"
                        % (asset.filename, attempt + 1, last_error),
                        level="warning",
                    )
                    time.sleep(min(2.0, 0.5 * (attempt + 1)))
                else:
                    file.status = "failed"
                    file.error = last_error
                    self._log(
                        "%s: 复制失败: %s" % (asset.filename, last_error),
                        level="error",
                    )

    def _copy_stream(self, source_path: str, dest_path: str, file: PlannedFile) -> None:
        ensure_directory(os.path.dirname(dest_path))
        part = dest_path + ".part"
        digest = hashlib.sha256() if self.options.compute_sha256 else None
        written = 0
        try:
            with open(part, "wb") as out:
                for chunk in self.source.iter_file(source_path, chunk_size=1024 * 1024):
                    if self.cancel_event.is_set():
                        raise TransferCancelled("用户取消")
                    out.write(chunk)
                    written += len(chunk)
                    if digest is not None:
                        digest.update(chunk)
                    self._emit_progress(
                        "copying",
                        file=file.asset.filename,
                        file_bytes_done=written,
                        file_bytes_total=file.source_size,
                    )
                out.flush()
                os.fsync(out.fileno())
            os.replace(part, dest_path)
            if digest is not None:
                file.sha256 = digest.hexdigest()
        finally:
            if os.path.exists(part):
                try:
                    os.remove(part)
                except OSError:
                    pass

    def _set_file_time(self, path: str, asset: Asset) -> None:
        timestamp = asset.capture_ts
        if timestamp is None:
            timestamp = time.time()
        try:
            os.utime(path, (timestamp, timestamp))
        except OSError:
            pass

    def _cleanup_part(self, dest_path: str) -> None:
        part = dest_path + ".part"
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass

    def _resolve_source_path(self, asset: Asset) -> Optional[str]:
        if asset.source_path and self.source.exists(asset.source_path):
            return asset.source_path
        if self.dcim_index is not None:
            found = self.dcim_index.find(asset.filename)
            if found:
                return found
        return None

    def _claim(self, path: str) -> None:
        self._claimed_destinations.add(os.path.normcase(os.path.abspath(path)))

    # ------------------------------------------------------------------
    # 校验
    # ------------------------------------------------------------------
    def _validate_batch(self, batch: BatchResult, cancelled: bool = False) -> BatchValidation:
        planned_count = len(batch.files)
        planned_bytes = sum(int(file.source_size or 0) for file in batch.files)
        actual_count = 0
        actual_bytes = 0
        missing_paths = []
        mismatch_paths = []
        failed_files = 0

        for file in batch.files:
            if file.status not in ("transferred", "skipped_existing"):
                failed_files += 1
                continue
            if not os.path.isfile(file.dest_path):
                missing_paths.append(file.dest_path)
                continue
            try:
                size = os.path.getsize(file.dest_path)
            except OSError:
                missing_paths.append(file.dest_path)
                continue
            if size != int(file.source_size or 0):
                mismatch_paths.append(
                    "%s（源 %d / 目标 %d）" % (file.dest_path, file.source_size, size)
                )
                continue
            actual_count += 1
            actual_bytes += size

        passed = (
            not cancelled
            and failed_files == 0
            and not missing_paths
            and not mismatch_paths
            and actual_count == planned_count
            and actual_bytes == planned_bytes
        )
        note = ""
        if cancelled:
            note = "用户取消，批次未完整处理。"
        elif failed_files:
            note = "有 %d 个文件未能成功传输。" % failed_files
        return BatchValidation(
            batch_id=batch.batch_id,
            planned_count=planned_count,
            planned_bytes=planned_bytes,
            actual_count=actual_count,
            actual_bytes=actual_bytes,
            passed=passed,
            missing_paths=missing_paths,
            size_mismatch_paths=mismatch_paths,
            failed_files=failed_files,
            note=note,
        )

    def _apply_exif_metadata(self, batch: BatchResult) -> None:
        if not self.exiftool or not self.exiftool.available:
            return
        paths = [
            file.dest_path for file in batch.files
            if file.ok and os.path.isfile(file.dest_path)
        ]
        if not paths:
            return
        mapping = self.exiftool.read_metadata_batch(paths)
        if not mapping:
            return
        for file in batch.files:
            key = os.path.normcase(os.path.abspath(file.dest_path))
            metadata = mapping.get(key)
            if metadata:
                self.exiftool.apply_to_asset(file.asset, metadata)

    # ------------------------------------------------------------------
    # 状态 / 进度
    # ------------------------------------------------------------------
    def _save_running_state(self, batch_index: int, batch_total: int, validation: BatchValidation) -> None:
        self.records.save_state(
            {
                "run_id": self.records.run_id,
                "target_root": self.options.target_root,
                "album": self.album_name,
                "date_start": self.date_start_text,
                "date_end": self.date_end_text,
                "status": "running",
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "current_batch": batch_index,
                "batch_total": batch_total,
                "last_batch_passed": bool(validation.passed),
            }
        )

    def _emit_progress(self, phase: str, **kwargs) -> None:
        if self.on_progress is None:
            return
        now = time.time()
        if phase == "copying" and (now - self._last_progress_ts) < 0.2:
            return
        self._last_progress_ts = now
        elapsed = max(0.001, now - self._started_ts)
        file_bytes_done = kwargs.get("file_bytes_done", 0) if phase == "copying" else 0
        effective_bytes = self._bytes_done + file_bytes_done
        speed = effective_bytes / elapsed if effective_bytes else 0.0
        remaining = max(0, self._bytes_total - effective_bytes)
        eta = (remaining / speed) if speed > 0 else 0
        data = {
            "phase": phase,
            "batch_index": kwargs.get("batch_index", 0),
            "batch_total": kwargs.get("batch_total", 0),
            "batch_done": kwargs.get("batch_done", 0),
            "batch_planned": kwargs.get("batch_planned", 0),
            "file": kwargs.get("file", ""),
            "file_bytes_done": kwargs.get("file_bytes_done", 0),
            "file_bytes_total": kwargs.get("file_bytes_total", 0),
            "done_count": self._processed_count,
            "total_count": self._total_count,
            "bytes_done": effective_bytes,
            "bytes_total": self._bytes_total,
            "speed_bps": speed,
            "eta_seconds": eta,
            "message": kwargs.get("message", ""),
            "summary": kwargs.get("summary"),
        }
        try:
            self.on_progress(data)
        except Exception:
            logger.debug("进度回调异常", exc_info=True)

    def _log(self, message: str, level: str = "info") -> None:
        getattr(logger, level if level in ("debug", "info", "warning", "error") else "info")(message)
        if self.on_log:
            try:
                self.on_log(message)
            except Exception:
                pass

    def _wait_if_paused(self) -> None:
        while self.pause_event.is_set() and not self.cancel_event.is_set():
            time.sleep(0.2)


def run_local_simulation(
    source_root: str,
    target_root: str,
    assets: List[Asset],
    album_name: str,
    options: TransferOptions,
    record_store: RecordStore,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
) -> TransferSummary:
    selection = SelectionResult(assets=assets)
    engine = TransferEngine(
        source=LocalFileSource(source_root),
        record_store=record_store,
        album_name=album_name,
        options=options,
        selection=selection,
        cancel_event=cancel_event,
        pause_event=pause_event,
    )
    return engine.run()
