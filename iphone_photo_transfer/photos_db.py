"""读取 iPhone 的 Photos.sqlite，解析相册与照片元数据。

iPhone 通过 AFC 暴露的照片目录中通常包含：
    /PhotoData/Photos.sqlite
    /PhotoData/Photos.sqlite-wal
    /PhotoData/Photos.sqlite-shm

本模块把这三个文件复制到本地缓存后以只读方式查询。不同 iOS 版本的
CoreData 表名/关联表名可能略有差异，因此这里做了动态探测。
"""

import json
import os
import re
import shutil
import sqlite3
import time
from typing import Dict, List, Optional, Tuple

from .errors import PhotosDbError
from .models import AlbumInfo, Asset, SelectionResult
from .util import (
    APPLE_EPOCH_OFFSET,
    apple_epoch_to_datetimes,
    is_still,
    local_date_bounds_unix,
    media_type_of,
    parse_exif_datetime,
    strip_extension,
    timestamp_to_utc,
)


class PhotosDatabase:
    def __init__(
        self,
        connection: sqlite3.Connection,
        cache_dir: str = "",
        db_path: str = "",
        cleanup_on_close: bool = True,
    ):
        self.conn = connection
        if self.conn.row_factory is None:
            self.conn.row_factory = sqlite3.Row
        self.cache_dir = cache_dir
        self.db_path = db_path
        self.cleanup_on_close = cleanup_on_close
        self.asset_table = ""
        self.album_table = ""
        self.aa_table = ""
        self.aa_join = ""
        self.join_table = ""
        self.join_asset_col = ""
        self.join_album_col = ""
        self.asset_cols = set()
        self.album_cols = set()
        self.aa_cols = set()
        self._detect_schema()

# ------------------------------------------------------------------
    # 打开 / 关闭
    # ------------------------------------------------------------------
    @classmethod
    def from_afc(
        cls,
        afc,
        cache_root: str,
        on_status=None,
        cache_key: str = "",
        use_cache: bool = True,
    ) -> "PhotosDatabase":
        """从 AFC 拉取 Photos.sqlite 并打开。

        cache_key 建议使用设备 UDID。远端文件大小/修改时间未变时直接复用
        本地缓存，避免每次预估都重复复制数百 MB 的数据库。
        """
        os.makedirs(cache_root, exist_ok=True)
        if cache_key:
            safe_key = re.sub(r"[^A-Za-z0-9_.-]", "_", str(cache_key))[:80]
            cache_dir = os.path.join(cache_root, "photos_db_" + safe_key)
            persistent = bool(use_cache)
        else:
            cache_dir = os.path.join(
                cache_root,
                "photos_db_%s_%d" % (time.strftime("%Y%m%d_%H%M%S"), os.getpid()),
            )
            persistent = False
        os.makedirs(cache_dir, exist_ok=True)

        db_filename = "Photos.sqlite"
        remote_db = "/PhotoData/" + db_filename
        try:
            info = afc.stat(remote_db)
        except Exception as exc:
            raise PhotosDbError(
                "无法读取 %s。可能是 iOS 限制了照片数据库访问，"
                "或手机未解锁/未允许访问照片。原始错误: %s" % (remote_db, exc)
            )

        remote_size = int(info.get("st_size", 0) or 0)
        remote_mtime = int(info.get("st_mtime_ns", 0) or 0)
        local_db = os.path.join(cache_dir, db_filename)
        meta_path = os.path.join(cache_dir, "meta.json")
        meta = _read_json(meta_path)

        reuse = (
            persistent
            and os.path.isfile(local_db)
            and os.path.getsize(local_db) > 0
            and isinstance(meta, dict)
            and int(meta.get("remote_size", -1)) == remote_size
            and int(meta.get("remote_mtime_ns", -1)) == remote_mtime
        )

        try:
            if reuse:
                if on_status:
                    on_status("使用照片数据库缓存（%s）..." % _format_size(remote_size))
            else:
                if on_status:
                    on_status("正在读取照片数据库（%s）..." % _format_size(remote_size))
                for suffix in ("", "-wal", "-shm"):
                    path = local_db + suffix
                    if os.path.exists(path):
                        try:
                            os.remove(path)
                        except OSError:
                            pass
                cls._copy_afc_file(afc, remote_db, local_db)

                # WAL / SHM 是可选文件；缺失不影响主库读取。
                for suffix in ("-wal", "-shm"):
                    remote = remote_db + suffix
                    local = local_db + suffix
                    try:
                        if afc.exists(remote):
                            cls._copy_afc_file(afc, remote, local)
                    except Exception:
                        pass
                _write_json(
                    meta_path,
                    {
                        "remote_size": remote_size,
                        "remote_mtime_ns": remote_mtime,
                        "copied_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    },
                )

            db = cls._open_local(local_db, cache_dir, persistent)
            return db
        except Exception as exc:
            # 缓存可能损坏：删除后重新复制一次。
            if reuse:
                try:
                    shutil.rmtree(cache_dir, ignore_errors=True)
                    return cls.from_afc(
                        afc, cache_root, on_status=on_status,
                        cache_key=cache_key, use_cache=use_cache
                    )
                except Exception:
                    pass
            if not persistent:
                shutil.rmtree(cache_dir, ignore_errors=True)
            raise PhotosDbError("读取照片数据库失败: %s" % exc)

    @classmethod
    def _open_local(cls, local_db: str, cache_dir: str, persistent: bool) -> "PhotosDatabase":
        conn = sqlite3.connect(local_db)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA wal_checkpoint(FULL)")
            conn.execute("PRAGMA journal_mode=DELETE")
        except sqlite3.DatabaseError:
            pass
        return cls(
            conn,
            cache_dir=cache_dir,
            db_path=local_db,
            cleanup_on_close=not persistent,
        )

    @staticmethod
    def _copy_afc_file(afc, remote: str, local: str) -> None:
        tmp = local + ".part"
        try:
            with open(tmp, "wb") as f:
                for chunk in afc.iter_file(remote, chunk_size=1024 * 1024):
                    f.write(chunk)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, local)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass
        if self.cleanup_on_close and self.cache_dir:
            shutil.rmtree(self.cache_dir, ignore_errors=True)
            self.cache_dir = ""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    # ------------------------------------------------------------------
    # 结构探测
    # ------------------------------------------------------------------
    def _tables(self) -> set:
        return {
            row[0]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }

    def _columns(self, table: str) -> set:
        return {
            row[1]
            for row in self.conn.execute("PRAGMA table_info(%s)" % _quote(table))
        }

    def _detect_schema(self) -> None:
        tables = self._tables()
        if "ZASSET" in tables:
            self.asset_table = "ZASSET"
        elif "ZGENERICASSET" in tables:
            self.asset_table = "ZGENERICASSET"
        else:
            raise PhotosDbError("不支持的 Photos.sqlite：未找到 ZASSET/ZGENERICASSET 表")

        if "ZGENERICALBUM" in tables:
            self.album_table = "ZGENERICALBUM"
        elif "ZALBUM" in tables:
            self.album_table = "ZALBUM"
        else:
            raise PhotosDbError("不支持的 Photos.sqlite：未找到相册表")

        if "ZADDITIONALASSETATTRIBUTES" in tables:
            self.aa_table = "ZADDITIONALASSETATTRIBUTES"

        self.asset_cols = self._columns(self.asset_table)
        self.album_cols = self._columns(self.album_table)
        self.aa_cols = self._columns(self.aa_table) if self.aa_table else set()
        if self.aa_table:
            if "ZASSET" in self.aa_cols:
                self.aa_join = "aa.ZASSET = a.Z_PK"
            else:
                aa_asset_cols = [c for c in self.aa_cols if c.upper().endswith("ASSET")]
                if aa_asset_cols:
                    self.aa_join = "aa.%s = a.Z_PK" % _quote(aa_asset_cols[0])
                elif "ZADDITIONALATTRIBUTES" in self.asset_cols:
                    self.aa_join = "aa.Z_PK = a.ZADDITIONALATTRIBUTES"

        # 找出相册-资产关联表，例如 Z_28ASSETS(Z_28ALBUMS, Z_28ASSETS)。
        # 注意：Photos.sqlite 可能包含 RTREE 虚拟表，而部分 Python SQLite
        # 构建未启用 RTREE 模块；这类表无法 PRAGMA table_info，直接跳过。
        #
        # 真实 iOS 26 的 Z_33ASSETS 同时包含 Z_3ASSETS 和 Z_FOK_3ASSETS。
        # 后者不是普通的资产外键，必须优先选择形如 Z_3ASSETS 的列，
        # 否则相册会随机查不到照片。
        candidates = []
        for table in sorted(tables):
            if not table.startswith("Z_"):
                continue
            try:
                cols = self._columns(table)
            except sqlite3.OperationalError:
                continue
            asset_cols = [c for c in cols if c.upper().endswith("ASSETS")]
            album_cols = [c for c in cols if c.upper().endswith("ALBUMS")]
            if not asset_cols or not album_cols:
                continue

            def pick(values, suffix):
                exact = sorted(
                    c for c in values
                    if re.match(r"^Z_\d+%s$" % suffix, c, re.IGNORECASE)
                )
                normal = sorted(
                    c for c in values
                    if not c.upper().startswith("Z_FOK_")
                )
                return (exact or normal or sorted(values))[0]

            asset_col = pick(asset_cols, "ASSETS")
            album_col = pick(album_cols, "ALBUMS")
            score = 0
            if re.match(r"^Z_\d+ASSETS$", table, re.IGNORECASE):
                score += 4
            if re.match(r"^Z_\d+ASSETS$", asset_col, re.IGNORECASE):
                score += 2
            if re.match(r"^Z_\d+ALBUMS$", album_col, re.IGNORECASE):
                score += 1
            candidates.append((score, table, asset_col, album_col))

        if candidates:
            candidates.sort(key=lambda item: (-item[0], item[1]))
            _, self.join_table, self.join_asset_col, self.join_album_col = candidates[0]

        if not self.join_table:
            raise PhotosDbError(
                "不支持的 Photos.sqlite：未找到相册关联表。将无法按相册筛选。"
            )

    def schema_summary(self) -> Dict:
        return {
            "asset_table": self.asset_table,
            "album_table": self.album_table,
            "join_table": self.join_table,
            "join_asset_col": self.join_asset_col,
            "join_album_col": self.join_album_col,
            "aa_table": self.aa_table,
            "asset_columns": sorted(self.asset_cols),
        }

    # ------------------------------------------------------------------
    # 相册
    # ------------------------------------------------------------------
    def list_albums(self) -> List[AlbumInfo]:
        where = ["Z_PK IS NOT NULL"]
        if "ZTITLE" not in self.album_cols:
            raise PhotosDbError("相册表缺少 ZTITLE 字段")
        if "ZTRASHEDSTATE" in self.album_cols:
            where.append("(ZTRASHEDSTATE IS NULL OR ZTRASHEDSTATE = 0)")
        where.append("ZTITLE IS NOT NULL AND ZTITLE <> ''")

        kind_expr = "ZKIND" if "ZKIND" in self.album_cols else "NULL"
        rows = list(
            self.conn.execute(
                "SELECT Z_PK AS pk, ZTITLE AS title, %s AS kind "
                "FROM %s WHERE %s ORDER BY ZTITLE COLLATE NOCASE"
                % (kind_expr, _quote(self.album_table), " AND ".join(where))
            )
        )

        counts = self._album_asset_counts()
        albums = []
        for row in rows:
            try:
                kind = int(row["kind"] or 0)
            except (TypeError, ValueError):
                kind = 0
            albums.append(
                AlbumInfo(
                    pk=int(row["pk"]),
                    title=str(row["title"]),
                    kind=kind,
                    asset_count=int(counts.get(int(row["pk"]), 0)),
                    is_smart=(kind not in (0, 2)),
                )
            )
        return albums

    def _album_asset_counts(self) -> Dict[int, int]:
        still_condition = _still_sql("a.ZFILENAME")
        conditions = [still_condition, "a.ZFILENAME IS NOT NULL", "a.ZFILENAME <> ''"]
        conditions.extend(self._common_asset_conditions())
        sql = (
            "SELECT j.%s AS album_pk, COUNT(*) AS cnt "
            "FROM %s j JOIN %s a ON j.%s = a.Z_PK "
            "WHERE %s GROUP BY j.%s"
            % (
                _quote(self.join_album_col),
                _quote(self.join_table),
                _quote(self.asset_table),
                _quote(self.join_asset_col),
                " AND ".join(conditions),
                _quote(self.join_album_col),
            )
        )
        result = {}
        for row in self.conn.execute(sql):
            result[int(row["album_pk"])] = int(row["cnt"])
        return result

    def find_album(self, title: str) -> Optional[AlbumInfo]:
        target = (title or "").strip().casefold()
        if not target:
            return None
        albums = self.list_albums()
        for album in albums:
            if album.title.strip().casefold() == target:
                return album
        return None

    def album_title(self, album_pk: int) -> str:
        try:
            row = self.conn.execute(
                "SELECT ZTITLE FROM %s WHERE Z_PK = ?" % _quote(self.album_table),
                (int(album_pk),),
            ).fetchone()
            return str(row[0]) if row and row[0] is not None else ""
        except Exception:
            return ""

    # ------------------------------------------------------------------
    # 照片列表
    # ------------------------------------------------------------------
    def get_assets(
        self,
        album_pk: int,
        start_date=None,
        end_date=None,
        include_hidden: bool = False,
    ) -> SelectionResult:
        date_conditions, date_params = self._asset_filters(
            start_date, end_date, include_hidden
        )
        where = ["j.%s = ?" % _quote(self.join_album_col)]
        params = [int(album_pk)] + date_params
        where.extend(date_conditions)

        select_sql = self._select_sql()
        from_sql = self._from_sql()
        sql = (
            "%s %s JOIN %s j ON j.%s = a.Z_PK WHERE %s"
            % (
                select_sql,
                from_sql,
                _quote(self.join_table),
                _quote(self.join_asset_col),
                " AND ".join(where),
            )
        )
        rows = list(self.conn.execute(sql, params))
        video_rows = self._query_video_rows(
            album_pk=album_pk,
            start_date=start_date,
            end_date=end_date,
            include_hidden=include_hidden,
        )
        return self._build_selection(rows, video_rows, album_pk=album_pk)

    def get_assets_by_date(
        self,
        start_date=None,
        end_date=None,
        include_hidden: bool = False,
    ) -> SelectionResult:
        where, params = self._asset_filters(start_date, end_date, include_hidden)
        sql = "%s %s WHERE %s" % (
            self._select_sql(),
            self._from_sql(),
            " AND ".join(where) if where else "1=1",
        )
        rows = list(self.conn.execute(sql, params))
        video_rows = self._query_video_rows(
            album_pk=None,
            start_date=start_date,
            end_date=end_date,
            include_hidden=include_hidden,
        )
        return self._build_selection(rows, video_rows, album_pk=None)

    def _select_sql(self) -> str:
        fields = ["a.Z_PK AS pk"]
        fields.append(self._expr("uuid", "a", self.asset_cols, "ZUUID"))
        fields.append(self._expr("filename", "a", self.asset_cols, "ZFILENAME"))
        fields.append(self._expr("directory", "a", self.asset_cols, "ZDIRECTORY"))
        fields.append(self._expr("date_created", "a", self.asset_cols, "ZDATECREATED"))
        fields.append(self._expr("cloud_state", "a", self.asset_cols, "ZCLOUDLOCALSTATE"))
        fields.append(self._expr("favorite", "a", self.asset_cols, "ZFAVORITE"))

        # GPS 可能在 ZASSET，也可能在 ZADDITIONALASSETATTRIBUTES。
        for alias, name in (
            ("latitude", "ZLATITUDE"),
            ("longitude", "ZLONGITUDE"),
            ("altitude", "ZALTITUDE"),
        ):
            if name in self.asset_cols:
                fields.append("a.%s AS %s" % (name, alias))
            elif self.aa_join and name in self.aa_cols:
                fields.append("aa.%s AS %s" % (name, alias))
            else:
                fields.append("NULL AS %s" % alias)

        if self.aa_join:
            fields.append(
                self._expr("db_size", "aa", self.aa_cols, "ZORIGINALFILESIZE")
            )
            fields.append(
                self._expr("exif_time", "aa", self.aa_cols, "ZEXIFTIMESTAMPSTRING")
            )
            fields.append(self._expr("live_flag", "aa", self.aa_cols, "ZLIVE"))
        elif "ZORIGINALFILESIZE" in self.asset_cols:
            fields.append("a.ZORIGINALFILESIZE AS db_size")
            fields.extend(["NULL AS exif_time", "NULL AS live_flag"])
        else:
            fields.extend(["NULL AS db_size", "NULL AS exif_time", "NULL AS live_flag"])

        return "SELECT " + ", ".join(fields)

    def _from_sql(self) -> str:
        from_sql = "FROM %s a" % _quote(self.asset_table)
        if self.aa_join:
            from_sql += " LEFT JOIN %s aa ON %s" % (_quote(self.aa_table), self.aa_join)
        return from_sql

    @staticmethod
    def _expr(alias: str, table: str, cols: set, column: str) -> str:
        if column in cols:
            return "%s.%s AS %s" % (table, column, alias)
        return "NULL AS %s" % alias

    def _common_asset_conditions(self) -> List[str]:
        conditions = []
        if "ZTRASHEDSTATE" in self.asset_cols:
            conditions.append("(a.ZTRASHEDSTATE IS NULL OR a.ZTRASHEDSTATE = 0)")
        if "ZHIDDEN" in self.asset_cols:
            conditions.append("(a.ZHIDDEN IS NULL OR a.ZHIDDEN = 0)")
        return conditions

    def _asset_filters(self, start_date, end_date, include_hidden: bool):
        conditions = []
        params = []
        if not include_hidden:
            conditions.extend(self._common_asset_conditions())
        elif "ZTRASHEDSTATE" in self.asset_cols:
            conditions.append("(a.ZTRASHEDSTATE IS NULL OR a.ZTRASHEDSTATE = 0)")
        conditions.append(_still_sql("a.ZFILENAME"))
        conditions.append("a.ZFILENAME IS NOT NULL AND a.ZFILENAME <> ''")
        start_apple, end_apple = _apple_bounds(start_date, end_date)
        if start_apple is not None:
            conditions.append("a.ZDATECREATED >= ?")
            params.append(start_apple)
        if end_apple is not None:
            conditions.append("a.ZDATECREATED < ?")
            params.append(end_apple)
        return conditions, params

    def _query_video_rows(
        self,
        album_pk: Optional[int],
        start_date,
        end_date,
        include_hidden: bool,
    ) -> List[sqlite3.Row]:
        conditions = [_video_sql("a.ZFILENAME"), "a.ZFILENAME IS NOT NULL"]
        if not include_hidden:
            conditions.extend(self._common_asset_conditions())
        else:
            if "ZTRASHEDSTATE" in self.asset_cols:
                conditions.append("(a.ZTRASHEDSTATE IS NULL OR a.ZTRASHEDSTATE = 0)")
        start_apple, end_apple = _apple_bounds(start_date, end_date)
        if start_apple is not None:
            conditions.append("a.ZDATECREATED >= ?")
        if end_apple is not None:
            conditions.append("a.ZDATECREATED < ?")

        params = []
        if start_apple is not None:
            params.append(start_apple)
        if end_apple is not None:
            params.append(end_apple)

        join_sql = ""
        if album_pk is not None:
            join_sql = (
                " JOIN %s j ON j.%s = a.Z_PK"
                % (_quote(self.join_table), _quote(self.join_asset_col))
            )
            conditions.insert(0, "j.%s = ?" % _quote(self.join_album_col))
            params.insert(0, int(album_pk))

        sql = (
            "SELECT a.ZFILENAME AS filename, a.ZDIRECTORY AS directory "
            "FROM %s a%s WHERE %s"
            % (
                _quote(self.asset_table),
                join_sql,
                " AND ".join(conditions),
            )
        )
        return list(self.conn.execute(sql, params))

    def _build_selection(
        self,
        rows: List[sqlite3.Row],
        video_rows: List[sqlite3.Row],
        album_pk: Optional[int],
    ) -> SelectionResult:
        video_stems = set()
        for row in video_rows:
            filename = str(row["filename"] or "")
            directory = str(row["directory"] or "")
            video_stems.add((directory.casefold(), strip_extension(filename).casefold()))

        assets = []
        live_count = 0
        warnings = []
        for row in rows:
            asset = self._row_to_asset(row, video_stems)
            if asset is None:
                continue
            if asset.is_live:
                live_count += 1
            assets.append(asset)
        assets.sort(key=lambda item: item.sort_key)

        total_count = len(assets)
        if album_pk is not None:
            try:
                row = self.conn.execute(
                    "SELECT COUNT(*) FROM %s a JOIN %s j ON j.%s = a.Z_PK "
                    "WHERE j.%s = ? AND %s"
                    % (
                        _quote(self.asset_table),
                        _quote(self.join_table),
                        _quote(self.join_asset_col),
                        _quote(self.join_album_col),
                        _still_sql("a.ZFILENAME"),
                    ),
                    (int(album_pk),),
                ).fetchone()
                total_count = int(row[0]) if row else len(assets)
            except Exception:
                total_count = len(assets)

        if not assets:
            warnings.append("该相册在所选时间范围内没有可导出的静态照片。")
        if video_rows:
            warnings.append(
                "已跳过 %d 个视频/动态视频文件（包含 Live Photo 的 MOV）。"
                % len(video_rows)
            )
        return SelectionResult(
            assets=assets,
            skipped_video_count=len(video_rows),
            live_photo_count=live_count,
            total_album_count=total_count,
            warnings=warnings,
        )

    def _row_to_asset(self, row: sqlite3.Row, video_stems: set) -> Optional[Asset]:
        filename = str(row["filename"] or "").strip()
        if not filename or not is_still(filename):
            return None
        directory = str(row["directory"] or "").replace("\\", "/").strip("/")
        source_path = "/" + directory + "/" + filename if directory else "/" + filename
        source_path = source_path.replace("//", "/")

        local_dt, utc_dt, ts = apple_epoch_to_datetimes(row["date_created"])
        time_source = "photos_db"
        exif_time = row["exif_time"]
        if local_dt is None and exif_time:
            parsed = parse_exif_datetime(str(exif_time))
            if parsed is not None:
                local_dt = parsed
                ts = parsed.astimezone().timestamp()
                utc_dt = timestamp_to_utc(ts)
                time_source = "exif_string"

        live_flag = row["live_flag"]
        is_live = False
        if live_flag is not None:
            try:
                is_live = bool(int(live_flag))
            except (TypeError, ValueError):
                is_live = bool(live_flag)
        if (directory.casefold(), strip_extension(filename).casefold()) in video_stems:
            is_live = True

        latitude = _to_float(row["latitude"])
        longitude = _to_float(row["longitude"])
        # 没有完整的经纬度对时一律留空；-180/0 等是照片库的占位值。
        if (
            latitude is None
            or longitude is None
            or (latitude == 0.0 and longitude == 0.0)
            or not (-90.0 <= latitude <= 90.0)
            or not (-180.0 <= longitude <= 180.0)
        ):
            latitude = None
            longitude = None
        gps_source = "photos_db" if latitude is not None and longitude is not None else ""

        try:
            db_size = int(float(row["db_size"] or 0))
        except (TypeError, ValueError):
            db_size = 0

        cloud_state = None
        if row["cloud_state"] is not None:
            try:
                cloud_state = int(row["cloud_state"])
            except (TypeError, ValueError):
                cloud_state = None

        return Asset(
            asset_id=str(row["uuid"] or row["pk"]),
            uuid=str(row["uuid"] or ""),
            filename=filename,
            directory=directory,
            source_path=source_path,
            media_type=media_type_of(filename),
            db_size=db_size,
            capture_utc=utc_dt,
            capture_local=local_dt,
            capture_ts=ts,
            latitude=latitude,
            longitude=longitude,
            altitude=_to_float(row["altitude"]),
            is_live=is_live,
            time_source=time_source,
            gps_source=gps_source,
            exif_timestamp=str(exif_time or ""),
            cloud_state=cloud_state,
        )


def _quote(identifier: str) -> str:
    return '"' + str(identifier).replace('"', '""') + '"'


def _still_sql(column: str) -> str:
    extensions = ["'.heic'", "'.heif'", "'.jpg'", "'.jpeg'", "'.png'", "'.tif'", "'.tiff'", "'.dng'", "'.raw'"]
    return "(" + " OR ".join("LOWER(%s) LIKE '%%%s'" % (column, ext.strip("'")) for ext in extensions) + ")"


def _video_sql(column: str) -> str:
    extensions = ["'.mov'", "'.mp4'", "'.m4v'", "'.avi'", "'.3gp'"]
    return "(" + " OR ".join("LOWER(%s) LIKE '%%%s'" % (column, ext.strip("'")) for ext in extensions) + ")"


def _apple_bounds(start_date, end_date) -> Tuple[Optional[float], Optional[float]]:
    start_unix, end_unix = local_date_bounds_unix(start_date, end_date)
    start_apple = start_unix - APPLE_EPOCH_OFFSET if start_unix is not None else None
    end_apple = end_unix - APPLE_EPOCH_OFFSET if end_unix is not None else None
    return start_apple, end_apple


def _to_float(value) -> Optional[float]:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if result != result:  # NaN
        return None
    return result


def _format_size(size) -> str:
    try:
        size = float(size or 0)
    except (TypeError, ValueError):
        return "未知大小"
    if size < 1024 * 1024:
        return "%.0f KB" % (size / 1024.0)
    if size < 1024 * 1024 * 1024:
        return "%.1f MB" % (size / (1024.0 * 1024.0))
    return "%.2f GB" % (size / (1024.0 * 1024.0 * 1024.0))


def _read_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(path: str, data) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except OSError:
        pass

