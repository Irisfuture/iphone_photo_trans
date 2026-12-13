"""选择结果预估、分批与目标路径规划。"""

import math
import os
from typing import Dict, List, Optional, Sequence

from .models import Asset, EstimateResult, SelectionResult
from .util import (
    ensure_directory,
    format_bytes,
    free_bytes,
    sanitize_component,
    unique_destination,
)

SPACE_MARGIN_RATIO = 0.05
SPACE_MARGIN_BYTES = 200 * 1024 * 1024  # 200MB


def build_batches(assets: Sequence[Asset], batch_size: int = 50) -> List[List[Asset]]:
    try:
        size = max(1, int(batch_size))
    except (TypeError, ValueError):
        size = 50
    return [list(assets[index:index + size]) for index in range(0, len(assets), size)]


def estimate_selection(
    selection: SelectionResult,
    target_root: str,
    album_name: str,
    batch_size: int = 50,
    check_existing: bool = True,
) -> EstimateResult:
    assets = selection.assets
    total_bytes = 0
    unknown_size_count = 0
    for asset in assets:
        size = int(asset.db_size or 0)
        if size <= 0:
            unknown_size_count += 1
        else:
            total_bytes += size

    batch_count = int(math.ceil(len(assets) / float(max(1, batch_size)))) if assets else 0
    free = free_bytes(target_root) if target_root else 0

    existing_count = 0
    existing_bytes = 0
    if check_existing and target_root and album_name and assets:
        occupied = set()
        for asset in assets:
            dest = destination_path(target_root, album_name, asset, occupied)
            occupied.add(os.path.normcase(os.path.abspath(dest)))
            if os.path.isfile(dest):
                try:
                    actual = os.path.getsize(dest)
                except OSError:
                    actual = -1
                if asset.db_size and actual == int(asset.db_size):
                    existing_count += 1
                    existing_bytes += actual

    remaining_bytes = max(0, total_bytes - existing_bytes)
    required = int(remaining_bytes * (1.0 + SPACE_MARGIN_RATIO)) + SPACE_MARGIN_BYTES

    warnings = list(selection.warnings)
    if unknown_size_count:
        warnings.append(
            "有 %d 张照片的数据库大小未知，实际占用可能更高；传输时会按真实大小统计。"
            % unknown_size_count
        )
    if free and required > free:
        warnings.append("目标磁盘空间不足：预计需要 %s，可用 %s。" % (format_bytes(required), format_bytes(free)))
    if selection.skipped_video_count:
        warnings.append("Live Photo 的 MOV 将不会复制，因此本预估不包含视频大小。")

    return EstimateResult(
        photo_count=len(assets),
        live_photo_count=selection.live_photo_count,
        skipped_video_count=selection.skipped_video_count,
        total_bytes=total_bytes,
        unknown_size_count=unknown_size_count,
        batch_count=batch_count,
        batch_size=max(1, int(batch_size)),
        existing_count=existing_count,
        existing_bytes=existing_bytes,
        free_bytes=free,
        required_bytes=required,
        enough_space=(not free or required <= free),
        warnings=warnings,
    )


def destination_path(
    target_root: str,
    album_name: str,
    asset: Asset,
    occupied: Optional[set] = None,
) -> str:
    album_folder = sanitize_component(album_name or "未命名相册", "未命名相册")
    year_folder = sanitize_component(asset.year_folder, "未知年份")
    date_folder = sanitize_component(asset.date_folder, "未知日期")
    directory = os.path.join(target_root, album_folder, year_folder, date_folder)
    return unique_destination(
        directory, asset.filename, occupied=occupied, ignore_existing=True
    )


def plan_destinations(
    target_root: str,
    album_name: str,
    assets: Sequence[Asset],
) -> Dict[str, str]:
    """返回 asset_id -> 目标路径。只做路径规划，不创建文件。"""
    occupied = set()
    result = {}
    for asset in assets:
        path = destination_path(target_root, album_name, asset, occupied)
        occupied.add(os.path.normcase(os.path.abspath(path)))
        result[asset.asset_id] = path
    return result


def ensure_parent(path: str) -> None:
    ensure_directory(os.path.dirname(path))
