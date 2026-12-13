"""无法读取 Photos.sqlite 时的降级方案：直接扫描 /DCIM。"""

import posixpath
from datetime import datetime
from typing import Callable, Dict, List, Optional, Set

from .errors import AfcError, PhotosDbError
from .models import Asset, SelectionResult
from .util import (
    is_still,
    is_video,
    local_date_bounds_unix,
    media_type_of,
    strip_extension,
    timestamp_to_local,
    timestamp_to_utc,
)


class DcimScanner:
    def __init__(self, afc, root: str = "/DCIM", on_status: Optional[Callable] = None):
        self.afc = afc
        self.root = root
        self.on_status = on_status

    def scan(self, start_date=None, end_date=None) -> SelectionResult:
        if not self.afc.exists(self.root):
            raise PhotosDbError(
                "无法访问 /DCIM。请解锁 iPhone，并在手机上允许访问照片。"
            )
        start_unix, end_unix = local_date_bounds_unix(start_date, end_date)

        files = []
        dirs_scanned = 0
        for directory in self._walk(self.root, max_depth=4):
            dirs_scanned += 1
            if self.on_status and dirs_scanned % 5 == 0:
                self.on_status("正在扫描 %s ..." % directory)
            try:
                names = self.afc.listdir(directory)
            except AfcError:
                continue
            for name in names:
                if name.startswith("."):
                    continue
                path = posixpath.join(directory, name)
                try:
                    info = self.afc.stat(path)
                except AfcError:
                    continue
                if info.get("st_ifmt") == "S_IFDIR":
                    continue
                mtime = info.get("st_mtime")
                ts = mtime.timestamp() if isinstance(mtime, datetime) else None
                files.append((path, name, int(info.get("st_size", 0) or 0), ts))

        video_stems: Set = set()
        for path, name, size, ts in files:
            if is_video(name):
                video_stems.add(
                    (posixpath.dirname(path).casefold(), strip_extension(name).casefold())
                )

        assets = []
        skipped_videos = 0
        live_count = 0
        for path, name, size, ts in files:
            if is_video(name):
                if _in_range(ts, start_unix, end_unix):
                    skipped_videos += 1
                continue
            if not is_still(name):
                continue
            if not _in_range(ts, start_unix, end_unix):
                continue

            local_dt = timestamp_to_local(ts) if ts is not None else None
            utc_dt = timestamp_to_utc(ts) if ts is not None else None
            directory = posixpath.dirname(path).strip("/")
            is_live = (
                posixpath.dirname(path).casefold(),
                strip_extension(name).casefold(),
            ) in video_stems
            if is_live:
                live_count += 1
            assets.append(
                Asset(
                    asset_id=path,
                    uuid="",
                    filename=name,
                    directory=directory,
                    source_path=path,
                    media_type=media_type_of(name),
                    db_size=size,
                    capture_local=local_dt,
                    capture_utc=utc_dt,
                    capture_ts=ts,
                    is_live=is_live,
                    time_source="file_mtime",
                )
            )

        assets.sort(key=lambda item: item.sort_key)
        warnings = [
            "当前使用“按时间扫描 DCIM”模式，日期依据设备文件时间，可能与拍摄时间有少量偏差。"
        ]
        if skipped_videos:
            warnings.append("已跳过 %d 个视频/动态视频文件（包含 Live Photo 的 MOV）。" % skipped_videos)
        if not assets:
            warnings.append("所选时间范围内没有可导出的静态照片。")
        return SelectionResult(
            assets=assets,
            skipped_video_count=skipped_videos,
            live_photo_count=live_count,
            total_album_count=len(assets),
            warnings=warnings,
        )

    def _walk(self, root: str, max_depth: int):
        stack = [(root, 0)]
        while stack:
            directory, depth = stack.pop()
            yield directory
            if depth >= max_depth:
                continue
            try:
                names = self.afc.listdir(directory)
            except AfcError:
                continue
            for name in names:
                if name.startswith("."):
                    continue
                path = posixpath.join(directory, name)
                try:
                    if self.afc.isdir(path):
                        stack.append((path, depth + 1))
                except AfcError:
                    continue


class DcimIndex:
    """文件名 -> 设备路径的索引，用于照片数据库缺少目录信息时兜底。"""

    def __init__(self, afc, root: str = "/DCIM"):
        self.afc = afc
        self.root = root
        self._map: Optional[Dict[str, List[str]]] = None

    def build(self) -> Dict[str, List[str]]:
        mapping: Dict[str, List[str]] = {}
        scanner = DcimScanner(self.afc, self.root)
        for directory in scanner._walk(self.root, max_depth=4):
            try:
                names = self.afc.listdir(directory)
            except AfcError:
                continue
            for name in names:
                if name.startswith("."):
                    continue
                path = posixpath.join(directory, name)
                try:
                    if self.afc.isdir(path):
                        continue
                except AfcError:
                    continue
                mapping.setdefault(name, []).append(path)
        self._map = mapping
        return mapping

    def find(self, filename: str) -> Optional[str]:
        if self._map is None:
            self.build()
        paths = self._map.get(filename, []) if self._map else []
        return paths[0] if paths else None

    def find_unique(self, filename: str) -> Optional[str]:
        if self._map is None:
            self.build()
        paths = self._map.get(filename, []) if self._map else []
        if len(paths) == 1:
            return paths[0]
        return None


def _in_range(ts, start_unix, end_unix) -> bool:
    if ts is None:
        return start_unix is None and end_unix is None
    if start_unix is not None and ts < start_unix:
        return False
    if end_unix is not None and ts >= end_unix:
        return False
    return True
