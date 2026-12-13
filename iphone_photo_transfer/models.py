"""数据结构定义。"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional


@dataclass
class DeviceInfo:
    name: str = "iPhone"
    product_type: str = ""
    product_version: str = ""
    build_version: str = ""
    udid: str = ""
    connection_type: str = "USB"

    @property
    def short_udid(self) -> str:
        if not self.udid:
            return ""
        return self.udid[-6:]

    @property
    def display(self) -> str:
        parts = [self.name or "iPhone"]
        if self.product_version:
            parts.append("iOS " + self.product_version)
        if self.short_udid:
            parts.append("UDID " + self.short_udid)
        return " / ".join(parts)


@dataclass
class AlbumInfo:
    pk: int
    title: str
    kind: int = 0
    asset_count: int = 0
    is_smart: bool = False

    @property
    def display_name(self) -> str:
        suffix = "（智能相册）" if self.is_smart else ""
        return "%s%s（%d 张）" % (self.title, suffix, self.asset_count)


@dataclass
class Asset:
    asset_id: str
    uuid: str
    filename: str
    directory: str
    source_path: str
    media_type: str
    db_size: int = 0
    capture_utc: Optional[datetime] = None
    capture_local: Optional[datetime] = None
    capture_ts: Optional[float] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    altitude: Optional[float] = None
    is_live: bool = False
    time_source: str = "photos_db"
    gps_source: str = ""
    exif_timestamp: str = ""
    cloud_state: Optional[int] = None

    @property
    def sort_key(self):
        if self.capture_ts is None:
            return (1, 0.0, self.filename.lower())
        return (0, self.capture_ts, self.filename.lower())

    @property
    def date_folder(self) -> str:
        if self.capture_local is None:
            return "未知日期"
        return self.capture_local.strftime("%Y-%m-%d")

    @property
    def year_folder(self) -> str:
        if self.capture_local is None:
            return "未知年份"
        return self.capture_local.strftime("%Y")


@dataclass
class SelectionResult:
    assets: List[Asset] = field(default_factory=list)
    skipped_video_count: int = 0
    live_photo_count: int = 0
    total_album_count: int = 0
    warnings: List[str] = field(default_factory=list)


@dataclass
class EstimateResult:
    photo_count: int = 0
    live_photo_count: int = 0
    skipped_video_count: int = 0
    total_bytes: int = 0
    unknown_size_count: int = 0
    batch_count: int = 0
    batch_size: int = 50
    existing_count: int = 0
    existing_bytes: int = 0
    free_bytes: int = 0
    required_bytes: int = 0
    enough_space: bool = True
    icloud_count: int = 0
    icloud_bytes: int = 0
    warnings: List[str] = field(default_factory=list)


@dataclass
class TransferOptions:
    target_root: str
    batch_size: int = 50
    compute_sha256: bool = False
    retries: int = 2
    fail_fast: bool = True
    album_name: str = ""


@dataclass
class PlannedFile:
    asset: Asset
    dest_path: str
    source_size: int = 0
    status: str = "pending"
    dest_size: int = 0
    sha256: str = ""
    error: str = ""
    device_mtime: str = ""
    metadata: Dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in ("transferred", "skipped_existing")


@dataclass
class BatchValidation:
    batch_id: str
    planned_count: int = 0
    planned_bytes: int = 0
    actual_count: int = 0
    actual_bytes: int = 0
    passed: bool = False
    missing_paths: List[str] = field(default_factory=list)
    size_mismatch_paths: List[str] = field(default_factory=list)
    failed_files: int = 0
    note: str = ""


@dataclass
class BatchResult:
    batch_id: str
    index: int
    files: List[PlannedFile] = field(default_factory=list)
    validation: Optional[BatchValidation] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    manifest_path: str = ""
    report_path: str = ""


@dataclass
class TransferSummary:
    run_id: str
    album_name: str
    target_root: str
    planned_count: int = 0
    transferred_count: int = 0
    skipped_existing_count: int = 0
    failed_count: int = 0
    missing_count: int = 0
    skipped_video_count: int = 0
    planned_bytes: int = 0
    transferred_bytes: int = 0
    batches_total: int = 0
    batches_passed: int = 0
    batches_failed: int = 0
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    status: str = "completed"
    error: str = ""

    @property
    def elapsed_seconds(self) -> float:
        if not self.started_at or not self.finished_at:
            return 0.0
        return max(0.0, (self.finished_at - self.started_at).total_seconds())
