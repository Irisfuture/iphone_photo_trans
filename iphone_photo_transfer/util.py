"""通用工具函数。"""

import json
import os
import shutil
import tempfile
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional, Tuple

APPLE_EPOCH_OFFSET = 978307200.0

STILL_EXTENSIONS = {
    ".heic", ".heif", ".jpg", ".jpeg", ".png",
    ".tif", ".tiff", ".dng", ".raw",
}
VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v", ".avi", ".3gp"}
SIDECAR_EXTENSIONS = {".aae"}

INVALID_FILENAME_CHARS = set('<>:"/\\|?*')
WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def extension_of(filename: str) -> str:
    return os.path.splitext(filename or "")[1].lower()


def is_still(filename: str) -> bool:
    return extension_of(filename) in STILL_EXTENSIONS


def is_video(filename: str) -> bool:
    return extension_of(filename) in VIDEO_EXTENSIONS


def is_sidecar(filename: str) -> bool:
    return extension_of(filename) in SIDECAR_EXTENSIONS


def media_type_of(filename: str) -> str:
    ext = extension_of(filename).lstrip(".")
    if not ext:
        return "未知"
    if ext == "jpeg":
        return "JPG"
    if ext == "tif":
        return "TIFF"
    return ext.upper()


def strip_extension(filename: str) -> str:
    return os.path.splitext(filename or "")[0]


def timestamp_to_local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts)


def timestamp_to_utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def apple_epoch_to_datetimes(seconds: Optional[float]):
    """把 Photos.sqlite 的 Apple epoch 转成本地时间/UTC 时间/Unix 时间戳。"""
    if seconds is None:
        return None, None, None
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return None, None, None
    if value <= 0:
        return None, None, None
    unix_ts = value + APPLE_EPOCH_OFFSET
    return timestamp_to_local(unix_ts), timestamp_to_utc(unix_ts), unix_ts


def local_date_bounds_unix(start_date: Optional[date], end_date: Optional[date]) -> Tuple[Optional[float], Optional[float]]:
    """返回本地日期的 [start, end) Unix 时间戳，结束日包含当天。"""
    start_ts = None
    end_ts = None
    if start_date is not None:
        start_ts = datetime.combine(start_date, time.min).astimezone().timestamp()
    if end_date is not None:
        end_ts = datetime.combine(end_date + timedelta(days=1), time.min).astimezone().timestamp()
    return start_ts, end_ts


def parse_date(value: str) -> Optional[date]:
    value = (value or "").strip()
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%d").date()


def validate_date_range(start_text: str, end_text: str) -> Tuple[Optional[date], Optional[date]]:
    start_date = parse_date(start_text)
    end_date = parse_date(end_text)
    if start_date and end_date and start_date > end_date:
        raise ValueError("开始日期不能晚于结束日期")
    return start_date, end_date


def parse_exif_datetime(value: str) -> Optional[datetime]:
    """解析 EXIF 的 'YYYY:MM:DD HH:MM:SS' 格式（相机本地时间）。"""
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    return None


def sanitize_component(name: str, fallback: str = "未命名") -> str:
    """清理 Windows 不允许的文件夹/文件名，保留原扩展名。"""
    if name is None:
        return fallback
    text = unicodedata.normalize("NFC", str(name))
    chars = []
    for ch in text:
        if ch in INVALID_FILENAME_CHARS or ord(ch) < 32:
            chars.append("_")
        else:
            chars.append(ch)
    cleaned = "".join(chars).strip().rstrip(". ")
    if not cleaned:
        cleaned = fallback

    stem, ext = os.path.splitext(cleaned)
    if stem.upper() in WINDOWS_RESERVED:
        cleaned = "_" + cleaned

    if len(cleaned) > 120:
        ext = ext[:20]
        stem = cleaned[: 120 - len(ext)].rstrip(". ")
        cleaned = stem + ext

    return cleaned or fallback


def unique_destination(
    directory: str,
    filename: str,
    occupied=None,
    ignore_existing: bool = False,
) -> str:
    """生成不冲突的文件名。

    ignore_existing=True 时只避开本次计划内重名，用于预估/固定计划；
    默认会同时避开磁盘上已有文件，避免覆盖。
    """
    occupied = occupied if occupied is not None else set()
    safe_name = sanitize_component(filename, fallback="未命名文件")
    stem, ext = os.path.splitext(safe_name)
    candidate = safe_name
    index = 2
    while True:
        full = os.path.join(directory, candidate)
        key = os.path.normcase(os.path.abspath(full))
        exists = (not ignore_existing) and os.path.exists(full)
        if key not in occupied and not exists:
            return full
        candidate = "%s_%d%s" % (stem, index, ext)
        index += 1


def format_bytes(size: Optional[float]) -> str:
    size = float(size or 0)
    units = ["B", "KB", "MB", "GB", "TB"]
    value = size
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            if unit == "B":
                return "%d %s" % (int(value), unit)
            return "%.2f %s" % (value, unit)
        value /= 1024.0
    return "%.2f TB" % value


def format_speed(bytes_per_second: float) -> str:
    return format_bytes(bytes_per_second) + "/s"


def format_datetime(value: Optional[datetime]) -> str:
    if value is None:
        return ""
    return value.strftime("%Y-%m-%d %H:%M:%S")


def format_datetime_utc(value: Optional[datetime]) -> str:
    if value is None:
        return ""
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def free_bytes(path: str) -> int:
    target = path
    while target and not os.path.exists(target):
        parent = os.path.dirname(target)
        if parent == target:
            break
        target = parent
    try:
        return int(shutil.disk_usage(target).free)
    except OSError:
        return 0


def ensure_directory(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def read_json(path: str, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json_atomic(path: str, data: Any) -> None:
    ensure_directory(os.path.dirname(path) or ".")
    folder = os.path.dirname(path) or "."
    fd, temp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def run_id_now() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def human_duration(seconds: float) -> str:
    seconds = max(0, int(seconds or 0))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return "%d 小时 %d 分 %d 秒" % (hours, minutes, secs)
    if minutes:
        return "%d 分 %d 秒" % (minutes, secs)
    return "%d 秒" % secs
