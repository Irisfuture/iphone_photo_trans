"""可选的 ExifTool 元数据读取。

ExifTool 是便携式程序，不要求安装。把 Windows 版解压到
tools/exiftool/ 下即可启用。没有它时，时间/GPS 仍可来自
Photos.sqlite，只是缺少逐文件独立校验与 EXIF 补全。
"""

import json
import os
import shutil
import subprocess
import tempfile
from typing import Dict, List, Optional

from .util import parse_exif_datetime


def find_exiftool(project_root: Optional[str] = None) -> Optional[str]:
    project_root = project_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = [
        os.path.join(project_root, "tools", "exiftool", "exiftool.exe"),
        os.path.join(project_root, "tools", "exiftool", "exiftool(-k).exe"),
        os.path.join(project_root, "tools", "exiftool(-k).exe"),
        os.path.join(project_root, "tools", "exiftool.exe"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return shutil.which("exiftool")


class ExifTool:
    def __init__(self, executable: Optional[str] = None):
        self.executable = executable or find_exiftool()

    @property
    def available(self) -> bool:
        return bool(self.executable and os.path.isfile(self.executable))

    def read_metadata_batch(self, paths: List[str]) -> Dict[str, dict]:
        if not self.available or not paths:
            return {}
        fd, list_path = tempfile.mkstemp(prefix="exiftool_list_", suffix=".txt")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                for path in paths:
                    f.write(path + "\n")
            command = [
                self.executable,
                "-@", list_path,
                "-json",
                "-n",
                "-charset", "filename=utf8",
                "-DateTimeOriginal",
                "-CreateDate",
                "-OffsetTimeOriginal",
                "-GPSLatitude",
                "-GPSLongitude",
                "-GPSAltitude",
                "-Make",
                "-Model",
                "-FileModifyDate",
            ]
            completed = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=max(60, len(paths) * 3),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            stdout = completed.stdout.decode("utf-8", errors="replace").strip()
            if not stdout:
                return {}
            data = json.loads(stdout)
            result = {}
            for item in data:
                source = item.get("SourceFile") or ""
                if not source:
                    continue
                key = os.path.normcase(os.path.abspath(source))
                result[key] = item
            return result
        except Exception:
            return {}
        finally:
            try:
                os.remove(list_path)
            except OSError:
                pass

    @staticmethod
    def apply_to_asset(asset, metadata: dict) -> None:
        """用 EXIF 补全/校正资产元数据。不覆盖已有的 Photos.sqlite 值。"""
        if not metadata:
            return
        exif_time = metadata.get("DateTimeOriginal") or metadata.get("CreateDate")
        parsed = parse_exif_datetime(str(exif_time)) if exif_time else None

        if asset.capture_local is None and parsed is not None:
            asset.capture_local = parsed
            asset.capture_ts = parsed.astimezone().timestamp()
            from .util import timestamp_to_utc
            asset.capture_utc = timestamp_to_utc(asset.capture_ts)
            asset.time_source = "exif"

        latitude = _to_float(metadata.get("GPSLatitude"))
        longitude = _to_float(metadata.get("GPSLongitude"))
        if asset.latitude is None and latitude is not None:
            asset.latitude = latitude
            asset.gps_source = "exif"
        if asset.longitude is None and longitude is not None:
            asset.longitude = longitude
            asset.gps_source = "exif"
        if asset.altitude is None:
            altitude = _to_float(metadata.get("GPSAltitude"))
            if altitude is not None:
                asset.altitude = altitude


def _to_float(value) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
