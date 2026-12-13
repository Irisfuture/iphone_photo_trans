import csv
import os
import sqlite3
import struct
import tempfile
import unittest
from datetime import datetime

from iphone_photo_transfer.afc import AfcClient, AfcFileNotFoundError
from iphone_photo_transfer.icloud import partition_assets, wait_for_icloud_download
from iphone_photo_transfer.models import (
    Asset,
    DeviceInfo,
    SelectionResult,
    TransferOptions,
)
from iphone_photo_transfer.photos_db import PhotosDatabase
from iphone_photo_transfer.planner import build_batches, estimate_selection
from iphone_photo_transfer.util import sanitize_component
from iphone_photo_transfer.records import RecordStore
from iphone_photo_transfer.transfer import LocalFileSource, TransferEngine
from iphone_photo_transfer.util import APPLE_EPOCH_OFFSET


def _apple_ts(year, month, day, hour=12):
    return datetime(year, month, day, hour).astimezone().timestamp() - APPLE_EPOCH_OFFSET


class PhotosDbTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp.name, "Photos.sqlite")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE ZASSET (
                Z_PK INTEGER PRIMARY KEY,
                ZUUID TEXT,
                ZFILENAME TEXT,
                ZDIRECTORY TEXT,
                ZDATECREATED REAL,
                ZLATITUDE REAL,
                ZLONGITUDE REAL,
                ZTRASHEDSTATE INTEGER DEFAULT 0,
                ZHIDDEN INTEGER DEFAULT 0
            );
            CREATE TABLE ZADDITIONALASSETATTRIBUTES (
                Z_PK INTEGER PRIMARY KEY,
                ZASSET INTEGER,
                ZORIGINALFILESIZE INTEGER,
                ZEXIFTIMESTAMPSTRING TEXT,
                ZLIVE INTEGER DEFAULT 0
            );
            CREATE TABLE ZGENERICALBUM (
                Z_PK INTEGER PRIMARY KEY,
                ZTITLE TEXT,
                ZKIND INTEGER
            );
            CREATE TABLE Z_28ASSETS (
                Z_28ALBUMS INTEGER,
                Z_28ASSETS INTEGER
            );
            """
        )
        conn.execute("INSERT INTO ZGENERICALBUM VALUES (1, '旅行', 2)")
        conn.execute("INSERT INTO ZGENERICALBUM VALUES (2, '空相册', 2)")
        rows = [
            (1, "uuid-1", "IMG_0001.HEIC", "DCIM/100APPLE", _apple_ts(2024, 5, 1), 39.9, 116.4, 0, 0),
            (2, "uuid-2", "IMG_0001.MOV", "DCIM/100APPLE", _apple_ts(2024, 5, 1), 39.9, 116.4, 0, 0),
            (3, "uuid-3", "IMG_0002.JPG", "DCIM/100APPLE", _apple_ts(2024, 6, 1), None, None, 0, 0),
            (4, "uuid-4", "IMG_0003.HEIC", "DCIM/100APPLE", _apple_ts(2023, 1, 1), None, None, 0, 0),
            (5, "uuid-5", "IMG_9999.HEIC", "DCIM/100APPLE", _apple_ts(2024, 5, 1), None, None, 1, 0),
        ]
        conn.executemany("INSERT INTO ZASSET VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        conn.executemany(
            "INSERT INTO ZADDITIONALASSETATTRIBUTES VALUES (?, ?, ?, ?, ?)",
            [
                (1, 1, 1000, "2024:05:01 10:00:00", 1),
                (2, 2, 500, "2024:05:01 10:00:00", 0),
                (3, 3, 2000, "2024:06:01 10:00:00", 0),
                (4, 4, 3000, None, 0),
                (5, 5, 4000, None, 0),
            ],
        )
        conn.execute("INSERT INTO Z_28ASSETS VALUES (1, 1)")
        conn.execute("INSERT INTO Z_28ASSETS VALUES (1, 2)")
        conn.execute("INSERT INTO Z_28ASSETS VALUES (1, 3)")
        conn.execute("INSERT INTO Z_28ASSETS VALUES (1, 4)")
        # 已删除照片不加入相册
        conn.commit()
        conn.close()

        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.db = PhotosDatabase(self.conn, cleanup_on_close=False)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_albums(self):
        albums = self.db.list_albums()
        travel = [album for album in albums if album.title == "旅行"][0]
        self.assertEqual(travel.asset_count, 3)
        empty = [album for album in albums if album.title == "空相册"][0]
        self.assertEqual(empty.asset_count, 0)

    def test_assets_and_live_photo(self):
        from datetime import date

        selection = self.db.get_assets(1, date(2024, 1, 1), date(2024, 12, 31))
        self.assertEqual(len(selection.assets), 2)
        self.assertEqual(selection.live_photo_count, 1)
        self.assertEqual(selection.skipped_video_count, 1)
        first = selection.assets[0]
        self.assertEqual(first.filename, "IMG_0001.HEIC")
        self.assertEqual(first.source_path, "/DCIM/100APPLE/IMG_0001.HEIC")
        self.assertTrue(first.is_live)
        self.assertEqual(first.db_size, 1000)
        self.assertAlmostEqual(first.latitude, 39.9)
        self.assertEqual(first.media_type, "HEIC")
        self.assertEqual(selection.assets[1].filename, "IMG_0002.JPG")

    def test_date_filter(self):
        from datetime import date

        selection = self.db.get_assets(1, date(2023, 1, 1), date(2023, 12, 31))
        self.assertEqual(len(selection.assets), 1)
        self.assertEqual(selection.assets[0].filename, "IMG_0003.HEIC")


class CoreTests(unittest.TestCase):
    def test_sanitize(self):
        self.assertEqual(sanitize_component('a<b>c:d/e\\f|g?h*'), "a_b_c_d_e_f_g_h_")
        self.assertTrue(sanitize_component("CON").startswith("_"))
        self.assertEqual(sanitize_component("  "), "未命名")
        self.assertEqual(sanitize_component("相册. "), "相册")

    def test_batches(self):
        assets = [Asset("id%d" % i, "", "f%d.HEIC" % i, "", "/f%d.HEIC" % i, "HEIC") for i in range(51)]
        batches = build_batches(assets, 50)
        self.assertEqual([len(batch) for batch in batches], [50, 1])
        self.assertEqual(build_batches([], 50), [])

    def test_azure(self):
        # 仅用于确保模块可被导入
        self.assertTrue(APPLE_EPOCH_OFFSET > 0)


class FakeAfcService:
    def __init__(self):
        self.buffer = b""
        self.files = {
            "/DCIM/100APPLE/IMG_0001.HEIC": b"hello-afc-world",
            "/empty.HEIC": b"",
        }
        self.offset = 0
        self.handle = 1
        self.closed = False
        self.socket = self

    def settimeout(self, _value):
        pass

    def close(self):
        self.closed = True

    def sendall(self, data):
        magic, entire_length, _this_length, _packet_num, op = struct.unpack(
            "<8sQQQQ", data[:40]
        )
        payload = data[40:entire_length]
        if op == 0x0A:  # GET_FILE_INFO
            path = payload.rstrip(b"\x00").decode()
            if path in self.files:
                info = (
                    "st_size\x00%d\x00st_ifmt\x00S_IFREG\x00"
                    "st_mtime\x001700000000000000000\x00"
                    "st_birthtime\x001700000000000000000\x00" % len(self.files[path])
                ).encode()
                self._response(2, info)
            elif path in ("/", "/DCIM"):
                self._response(2, b"st_size\x004096\x00st_ifmt\x00S_IFDIR\x00")
            else:
                self._status(8)
        elif op == 0x03:  # READ_DIR
            path = payload.rstrip(b"\x00").decode()
            if path == "/DCIM":
                self._response(2, b".\x00..\x00100APPLE\x00")
            elif path == "/DCIM/100APPLE":
                self._response(2, b".\x00..\x00IMG_0001.HEIC\x00")
            else:
                self._status(8)
        elif op == 0x0D:  # FILE_OPEN
            path = payload[8:].rstrip(b"\x00").decode()
            if path in self.files:
                self.offset = 0
                self.handle += 1
                self._response(2, struct.pack("<Q", self.handle))
            else:
                self._status(8)
        elif op == 0x0F:  # READ
            handle, size = struct.unpack("<QQ", payload[:16])
            path = "/DCIM/100APPLE/IMG_0001.HEIC"
            data = self.files.get(path, b"")[self.offset:self.offset + size]
            self.offset += len(data)
            self._response(2, data)
        elif op == 0x14:  # FILE_CLOSE
            self._status(0)
        else:
            self._status(15)

    def _response(self, op, payload):
        length = 40 + len(payload)
        self.buffer += struct.pack("<8sQQQQ", b"CFA6LPAA", length, length, 0, op) + payload

    def _status(self, status):
        self._response(1, struct.pack("<Q", status))

    def recvall(self, size):
        if len(self.buffer) < size:
            raise RuntimeError("fake AFC buffer underflow")
        data = self.buffer[:size]
        self.buffer = self.buffer[size:]
        return data


class FakeLockdown:
    def __init__(self):
        self.service = FakeAfcService()

    def start_lockdown_service(self, _name):
        return self.service


class AfcProtocolTests(unittest.TestCase):
    def setUp(self):
        self.service = FakeAfcService()
        self.lockdown = FakeLockdown()
        self.afc = AfcClient(self.lockdown)

    def tearDown(self):
        self.afc.close()

    def test_stat_and_exists(self):
        info = self.afc.stat("/DCIM/100APPLE/IMG_0001.HEIC")
        self.assertEqual(info["st_size"], len(b"hello-afc-world"))
        self.assertEqual(info["st_ifmt"], "S_IFREG")
        self.assertTrue(self.afc.exists("/DCIM/100APPLE/IMG_0001.HEIC"))
        self.assertFalse(self.afc.exists("/missing.HEIC"))
        self.assertTrue(self.afc.isdir("/DCIM"))

    def test_listdir(self):
        self.assertEqual(self.afc.listdir("/DCIM"), ["100APPLE"])
        self.assertEqual(self.afc.listdir("/DCIM/100APPLE"), ["IMG_0001.HEIC"])

    def test_stream(self):
        chunks = list(self.afc.iter_file("/DCIM/100APPLE/IMG_0001.HEIC", chunk_size=4))
        self.assertEqual(b"".join(chunks), b"hello-afc-world")
        self.assertEqual(list(self.afc.iter_file("/empty.HEIC")), [])

    def test_missing_file(self):
        with self.assertRaises(AfcFileNotFoundError):
            self.afc.stat("/missing.HEIC")


class SimulationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.source = os.path.join(self.temp.name, "source")
        self.target = os.path.join(self.temp.name, "target")
        os.makedirs(os.path.join(self.source, "sub"))
        os.makedirs(self.target)
        self.files = {
            "/IMG_0001.HEIC": b"heic-payload-1" * 100,
            "/sub/IMG_0002.JPG": b"jpg-payload-2" * 200,
        }
        for rel, data in self.files.items():
            path = os.path.join(self.source, rel.lstrip("/").replace("/", os.sep))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
        with open(os.path.join(self.source, "IMG_0001.MOV"), "wb") as f:
            f.write(b"mov-payload")
        self.assets = [
            Asset(
                asset_id=rel,
                uuid="",
                filename=os.path.basename(rel),
                directory=os.path.dirname(rel).strip("/"),
                source_path=rel,
                media_type="HEIC" if rel.endswith(".HEIC") else "JPG",
                db_size=len(data),
                capture_local=datetime(2024, 5, 1, 10, 0),
                capture_ts=datetime(2024, 5, 1, 10, 0).timestamp(),
                is_live=(rel == "/IMG_0001.HEIC"),
                time_source="file_mtime",
            )
            for rel, data in self.files.items()
        ]

    def tearDown(self):
        self.temp.cleanup()

    def _run(self, run_id="run1", resume=False):
        records = RecordStore(
            target_root=self.target,
            run_id=run_id,
            device_info=DeviceInfo(name="模拟设备"),
            album="测试相册",
            date_start="2024-01-01",
            date_end="2024-12-31",
        )
        try:
            engine = TransferEngine(
                source=LocalFileSource(self.source),
                record_store=records,
                album_name="测试相册",
                options=TransferOptions(
                    target_root=self.target,
                    batch_size=1,
                    retries=1,
                    fail_fast=True,
                    album_name="测试相册",
                ),
                selection=SelectionResult(assets=self.assets, live_photo_count=1, skipped_video_count=1),
                resume=resume,
            )
            return engine.run(), records
        finally:
            records.close()

    def test_simulation(self):
        summary, records = self._run()
        self.assertEqual(summary.transferred_count, 2)
        self.assertEqual(summary.batches_total, 2)
        self.assertEqual(summary.batches_passed, 2)
        self.assertEqual(summary.batches_failed, 0)
        self.assertTrue(os.path.isfile(records.index_csv_path))
        self.assertTrue(os.path.isfile(records.db_path))

        dests = []
        for root, _dirs, files in os.walk(self.target):
            if "_records" in root:
                continue
            for name in files:
                dests.append(os.path.join(root, name))
        self.assertEqual(len(dests), 2)
        self.assertFalse(any(path.upper().endswith(".MOV") for path in dests))
        for path in dests:
            with open(path, "rb") as f:
                data = f.read()
            self.assertIn(data, self.files.values())

        conn = sqlite3.connect(records.db_path)
        count = conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
        verified = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE batch_verified='通过'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 2)
        self.assertEqual(verified, 2)

        with open(records.index_csv_path, "r", encoding="utf-8-sig") as f:
            reader = list(csv.DictReader(f))
        self.assertEqual(len(reader), 2)
        self.assertIn("拍摄时间(本地)", reader[0])
        self.assertIn("目标路径", reader[0])

        # 同一 run_id 断点续传：已校验文件应全部跳过
        summary2, _records2 = self._run(run_id="run1", resume=True)
        self.assertEqual(summary2.planned_count, 0)
        self.assertEqual(summary2.transferred_count, 0)

    def test_estimate(self):
        result = estimate_selection(
            SelectionResult(assets=self.assets, live_photo_count=1, skipped_video_count=1),
            target_root=self.target,
            album_name="测试相册",
            batch_size=1,
        )
        self.assertEqual(result.photo_count, 2)
        self.assertEqual(result.batch_count, 2)
        self.assertEqual(result.skipped_video_count, 1)
        self.assertEqual(result.live_photo_count, 1)
        self.assertGreater(result.required_bytes, result.total_bytes)


class FakeExistsAfc:
    def __init__(self, existing):
        self.existing = set(existing)
        self.calls = 0

    def exists(self, path):
        self.calls += 1
        return path in self.existing


class ICloudLogicTests(unittest.TestCase):
    def _asset(self, name):
        return Asset(
            asset_id=name,
            uuid="",
            filename=name,
            directory="DCIM/100APPLE",
            source_path="/DCIM/100APPLE/" + name,
            media_type="JPG",
            db_size=100,
        )

    def test_partition(self):
        assets = [self._asset("a.jpg"), self._asset("b.jpg"), self._asset("c.jpg")]
        afc = FakeExistsAfc({"/DCIM/100APPLE/a.jpg", "/DCIM/100APPLE/c.jpg"})
        local, cloud = partition_assets(afc, assets)
        self.assertEqual([a.filename for a in local], ["a.jpg", "c.jpg"])
        self.assertEqual([a.filename for a in cloud], ["b.jpg"])

    def test_wait_download(self):
        assets = [self._asset("b.jpg"), self._asset("c.jpg")]

        class DynamicAfc:
            def __init__(self):
                self.calls = 0

            def exists(self, path):
                self.calls += 1
                return path.endswith("b.jpg") and self.calls >= 2

        newly, remaining = wait_for_icloud_download(
            DynamicAfc(), assets, timeout=1.0, interval=0.01
        )
        self.assertEqual([a.filename for a in newly], ["b.jpg"])
        self.assertEqual([a.filename for a in remaining], ["c.jpg"])

    def test_write_icloud_only(self):
        with tempfile.TemporaryDirectory() as temp:
            records = RecordStore(
                target_root=temp,
                run_id="icloud_test",
                device_info=DeviceInfo(name="测试设备"),
                album="测试相册",
            )
            try:
                assets = [self._asset("b.jpg"), self._asset("c.jpg")]
                path = records.write_icloud_only(assets, "连接失败，仅记录")
                self.assertTrue(os.path.isfile(path))
                rows = records.conn.execute(
                    "SELECT filename, status, batch_verified, dest_path, size_bytes, batch_id "
                    "FROM photos ORDER BY filename"
                ).fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0]["filename"], "b.jpg")
                self.assertEqual(rows[0]["status"], "仅iCloud未传输")
                self.assertEqual(rows[0]["batch_verified"], "不适用")
                self.assertEqual(rows[0]["dest_path"], "")
                self.assertEqual(rows[0]["batch_id"], "icloud_only")
                self.assertEqual(rows[0]["size_bytes"], 100)
            finally:
                records.close()


if __name__ == "__main__":
    unittest.main()
