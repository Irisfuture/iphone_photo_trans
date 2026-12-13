"""命令行诊断与传输入口。

常用：
    python -m iphone_photo_transfer.cli diagnose
    python -m iphone_photo_transfer.cli albums
    python -m iphone_photo_transfer.cli estimate --album "旅行" --from 2024-01-01 --to 2024-12-31 --dest E:\photo
    python -m iphone_photo_transfer.cli transfer --album "旅行" --from 2024-01-01 --to 2024-12-31 --dest E:\photo
    python -m iphone_photo_transfer.cli simulate --source .\sample --dest .\photo --album 测试
"""

import argparse
import os
import sys
import threading
import time
from datetime import datetime

from . import APP_NAME, __version__
from .dcim import DcimScanner
from .device import check_apple_service, connect, list_devices
from .errors import IphoneTransferError, PhotosDbError
from .exiftool import ExifTool
from .logging_utils import configure_logging
from .models import (
    Asset,
    DeviceInfo,
    SelectionResult,
    TransferOptions,
)
from .photos_db import PhotosDatabase
from .planner import estimate_selection
from .records import RecordStore
from .transfer import AfcFileSource, LocalFileSource, TransferEngine
from .util import (
    format_bytes,
    format_speed,
    human_duration,
    is_still,
    is_video,
    media_type_of,
    run_id_now,
    strip_extension,
    timestamp_to_utc,
    validate_date_range,
)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_ROOT = os.path.join(PROJECT_ROOT, ".cache")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iphone_photo_transfer", description="%s v%s" % (APP_NAME, __version__)
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("diagnose", help="检查 Apple Devices、设备、AFC 和照片数据库")
    sub.add_parser("albums", help="列出 iPhone 相册")
    sub.add_parser("list-dcim", help="列出 DCIM 中的静态图片（按时间模式）")

    for name in ("estimate", "transfer"):
        p = sub.add_parser(name, help="预估空间" if name == "estimate" else "导出照片")
        p.add_argument("--album", default="", help="相册名称；留空则按时间模式")
        p.add_argument("--from", dest="date_from", default="", help="开始日期 YYYY-MM-DD")
        p.add_argument("--to", dest="date_to", default="", help="结束日期 YYYY-MM-DD")
        p.add_argument("--dest", required=True, help="目标文件夹")
        p.add_argument("--batch-size", type=int, default=50, help="每批数量，默认 50")
        p.add_argument("--device", default=None, help="指定设备 UDID")
        if name == "transfer":
            p.add_argument("--yes", action="store_true", help="不再交互确认")
            p.add_argument("--resume", action="store_true", help="继续上次未完成任务")
            p.add_argument("--sha256", action="store_true", help="复制时计算 SHA-256")
            p.add_argument("--no-fail-fast", action="store_true", help="校验失败后继续下一批")
            p.add_argument("--retries", type=int, default=2, help="单文件重试次数")

    sim = sub.add_parser("simulate", help="用本机目录模拟传输（无需 iPhone）")
    sim.add_argument("--source", required=True, help="模拟源目录")
    sim.add_argument("--dest", required=True, help="目标目录")
    sim.add_argument("--album", default="模拟相册", help="相册名/输出文件夹名")
    sim.add_argument("--from", dest="date_from", default="", help="开始日期 YYYY-MM-DD")
    sim.add_argument("--to", dest="date_to", default="", help="结束日期 YYYY-MM-DD")
    sim.add_argument("--batch-size", type=int, default=50, help="每批数量")
    sim.add_argument("--yes", action="store_true", help="不再交互确认")
    return parser


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    configure_logging()
    try:
        if args.command == "diagnose":
            return cmd_diagnose(args)
        if args.command == "albums":
            return cmd_albums(args)
        if args.command == "list-dcim":
            return cmd_list_dcim(args)
        if args.command == "estimate":
            return cmd_estimate(args)
        if args.command == "transfer":
            return cmd_transfer(args)
        if args.command == "simulate":
            return cmd_simulate(args)
        parser.print_help()
        return 2
    except KeyboardInterrupt:
        print("\n已取消。")
        return 130
    except IphoneTransferError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 1
    except Exception as exc:
        print("未处理错误：%s" % exc, file=sys.stderr)
        import traceback

        traceback.print_exc()
        return 1


def cmd_diagnose(args) -> int:
    print("%s v%s" % (APP_NAME, __version__))
    print("Python:", sys.version.split()[0])
    installed, running, detail = check_apple_service()
    print("Apple Mobile Device Service: 已安装=%s 运行=%s" % (installed, running))
    if not installed:
        print("  → 请安装 Apple Devices（微软商店）或 iTunes。")
        return 1
    try:
        devices = list_devices()
    except Exception as exc:
        print("usbmuxd 连接失败：%s" % exc)
        return 1
    print("检测到设备数：%d" % len(devices))
    for device in devices:
        print("  - serial=%s type=%s" % (device.serial, device.connection_type))
    if not devices:
        print("请连接 iPhone、解锁并点“信任”。")
        return 1

    session = None
    db = None
    try:
        session = connect(pair_timeout=180)
        print("设备：%s" % session.info.display)
        afc = session.open_afc()
        try:
            stat = afc.stat("/PhotoData/Photos.sqlite")
            print("Photos.sqlite: %s 字节" % stat.get("st_size"))
        except Exception as exc:
            print("无法读取 Photos.sqlite：%s" % exc)
        try:
            db = PhotosDatabase.from_afc(
                afc, CACHE_ROOT, cache_key=session.info.udid
            )
            print("照片数据库结构：")
            for key, value in db.schema_summary().items():
                if key != "asset_columns":
                    print("  %s=%s" % (key, value))
            albums = db.list_albums()
            print("相册数：%d" % len(albums))
            for album in albums[:20]:
                print("  - %s" % album.display_name)
        except PhotosDbError as exc:
            print("照片数据库读取失败：%s" % exc)
            print("可继续使用“按时间扫描 DCIM”模式。")
    finally:
        if db is not None:
            db.close()
        if session is not None:
            session.close()
    return 0


def cmd_albums(args) -> int:
    session = None
    db = None
    try:
        session = connect(pair_timeout=180)
        print("设备：%s" % session.info.display)
        afc = session.open_afc()
        db = PhotosDatabase.from_afc(afc, CACHE_ROOT, cache_key=session.info.udid)
        for album in db.list_albums():
            print("%s\tpk=%s\tkind=%s" % (album.display_name, album.pk, album.kind))
    finally:
        if db is not None:
            db.close()
        if session is not None:
            session.close()
    return 0


def cmd_list_dcim(args) -> int:
    session = None
    try:
        session = connect(pair_timeout=180)
        print("设备：%s" % session.info.display)
        afc = session.open_afc()
        selection = DcimScanner(afc, on_status=lambda msg: print(msg)).scan()
        print("静态图片：%d 张，跳过视频：%d 个" % (len(selection.assets), selection.skipped_video_count))
        for asset in selection.assets[:30]:
            print("  %s  %s  %s" % (
                asset.capture_local.strftime("%Y-%m-%d %H:%M:%S") if asset.capture_local else "未知时间",
                format_bytes(asset.db_size),
                asset.source_path,
            ))
        return 0
    finally:
        if session is not None:
            session.close()


def _load_selection(
    session,
    album: str,
    date_from,
    date_to,
    allow_date_fallback: bool = True,
):
    afc = session.open_afc()
    db = None
    try:
        try:
            db = PhotosDatabase.from_afc(
                afc,
                CACHE_ROOT,
                on_status=lambda msg: print(msg),
                cache_key=session.info.udid,
            )
        except PhotosDbError as exc:
            if not allow_date_fallback:
                raise
            print("照片数据库读取失败，降级为按时间扫描 DCIM：%s" % exc)
            selection = DcimScanner(afc).scan(date_from, date_to)
            return selection, album or "按时间导出", "date", afc
        if not album:
            raise IphoneTransferError("请提供 --album，或使用按时间模式（照片数据库读取失败时自动启用）。")
        found = db.find_album(album)
        if found is None:
            names = "、".join(a.title for a in db.list_albums()[:20])
            raise IphoneTransferError("相册“%s”不存在。可选：%s" % (album, names))
        selection = db.get_assets(found.pk, date_from, date_to)
        return selection, found.title, "album", afc
    finally:
        if db is not None:
            db.close()


def cmd_estimate(args) -> int:
    start_date, end_date = validate_date_range(args.date_from, args.date_to)
    session = None
    try:
        session = connect(pair_timeout=180)
        print("设备：%s" % session.info.display)
        selection, album_name, mode, _afc = _load_selection(
            session, args.album, start_date, end_date
        )
        estimate = estimate_selection(
            selection,
            target_root=args.dest,
            album_name=album_name,
            batch_size=args.batch_size,
            check_existing=True,
        )
        print("模式：%s" % ("相册" if mode == "album" else "按时间扫描 DCIM"))
        print("相册/标签：%s" % album_name)
        print("照片数：%d" % estimate.photo_count)
        print("Live Photo：%d（MOV 不复制）" % estimate.live_photo_count)
        print("跳过视频：%d" % estimate.skipped_video_count)
        print("原始总大小：%s" % format_bytes(estimate.total_bytes))
        print("预计占用：%s" % format_bytes(estimate.required_bytes))
        print("目标可用：%s" % format_bytes(estimate.free_bytes))
        print("批次数：%d（每批 %d 张）" % (estimate.batch_count, estimate.batch_size))
        if estimate.warnings:
            print("提示：")
            for warning in estimate.warnings:
                print("  - " + warning)
        return 0 if estimate.photo_count else 2
    finally:
        if session is not None:
            session.close()


def cmd_transfer(args) -> int:
    start_date, end_date = validate_date_range(args.date_from, args.date_to)
    session = None
    records = None
    cancel_event = threading.Event()
    pause_event = threading.Event()
    try:
        session = connect(pair_timeout=180)
        print("设备：%s" % session.info.display)
        selection, album_name, mode, afc = _load_selection(
            session, args.album, start_date, end_date
        )
        if not selection.assets:
            print("没有可导出的静态照片。")
            return 2
        estimate = estimate_selection(
            selection,
            target_root=args.dest,
            album_name=album_name,
            batch_size=args.batch_size,
            check_existing=True,
        )
        print("准备导出 %d 张，预计 %s，%d 批（%s 模式）。" % (
            estimate.photo_count, format_bytes(estimate.required_bytes),
            estimate.batch_count, "相册" if mode == "album" else "按时间",
        ))
        if not estimate.enough_space:
            raise IphoneTransferError(
                "目标空间不足：需要 %s，可用 %s"
                % (format_bytes(estimate.required_bytes), format_bytes(estimate.free_bytes))
            )
        if not args.yes:
            answer = input("确认执行？输入 yes 继续：").strip().lower()
            if answer not in ("yes", "y", "是"):
                print("已取消。")
                return 0

        resume = bool(args.resume)
        run_id = run_id_now()
        if resume:
            state = RecordStore.load_state(args.dest)
            if state and state.get("run_id"):
                run_id = str(state["run_id"])
            else:
                resume = False
                print("没有找到可继续的任务，将开始新任务。")

        log_path = os.path.join(args.dest, "_records", "logs", run_id + ".log")
        configure_logging(log_path)
        records = RecordStore(
            target_root=args.dest,
            run_id=run_id,
            device_info=session.info,
            album=album_name,
            date_start=args.date_from,
            date_end=args.date_to,
            resume=resume,
        )
        dcim_index = None
        if mode == "album":
            from .dcim import DcimIndex
            dcim_index = DcimIndex(afc)
        options = TransferOptions(
            target_root=args.dest,
            batch_size=args.batch_size,
            compute_sha256=args.sha256,
            retries=args.retries,
            fail_fast=not args.no_fail_fast,
            album_name=album_name,
        )
        engine = TransferEngine(
            source=AfcFileSource(afc),
            record_store=records,
            album_name=album_name,
            options=options,
            selection=selection,
            cancel_event=cancel_event,
            pause_event=pause_event,
            exiftool=ExifTool(),
            dcim_index=dcim_index,
            resume=resume,
            date_start_text=args.date_from,
            date_end_text=args.date_to,
        )
        last_print = [0.0]

        def on_progress(data):
            now = time.time()
            if now - last_print[0] < 1.0 and data.get("phase") != "done":
                return
            last_print[0] = now
            if data.get("phase") == "done":
                return
            print(
                "[%d/%d] 批次 %s/%s  %s  %s  %s"
                % (
                    data.get("done_count", 0),
                    data.get("total_count", 0),
                    data.get("batch_index", 0),
                    data.get("batch_total", 0),
                    format_bytes(data.get("bytes_done", 0)),
                    format_speed(data.get("speed_bps", 0)),
                    data.get("file", ""),
                )
            )

        engine.on_progress = on_progress
        summary = engine.run()
        print("")
        print("完成：成功 %d，跳过已存在 %d，失败 %d（源文件缺失 %d），耗时 %s。" % (
            summary.transferred_count, summary.skipped_existing_count,
            summary.failed_count, summary.missing_count,
            human_duration(summary.elapsed_seconds),
        ))
        print("批次：%d 通过 / %d 失败" % (summary.batches_passed, summary.batches_failed))
        print("记录：%s" % os.path.join(args.dest, "_records"))
        return 0 if summary.status == "completed" else 1
    finally:
        if records is not None:
            records.close()
        if session is not None:
            session.close()


def cmd_simulate(args) -> int:
    start_date, end_date = validate_date_range(args.date_from, args.date_to)
    source = os.path.abspath(args.source)
    dest = os.path.abspath(args.dest)
    if not os.path.isdir(source):
        raise IphoneTransferError("模拟源目录不存在：%s" % source)
    if os.path.commonpath([source, dest]) == source:
        raise IphoneTransferError("目标目录不能位于模拟源目录内部，避免递归复制。")

    assets = []
    video_stems = set()
    for root, _dirs, files in os.walk(source):
        for name in files:
            if is_video(name):
                video_stems.add((os.path.normcase(root), strip_extension(name).casefold()))
    for root, _dirs, files in os.walk(source):
        for name in files:
            if not is_still(name):
                continue
            full = os.path.join(root, name)
            st = os.stat(full)
            local = datetime.fromtimestamp(st.st_mtime)
            if start_date and local.date() < start_date:
                continue
            if end_date and local.date() > end_date:
                continue
            rel = "/" + os.path.relpath(full, source).replace("\\", "/")
            is_live = (os.path.normcase(root), strip_extension(name).casefold()) in video_stems
            assets.append(
                Asset(
                    asset_id=rel,
                    uuid="",
                    filename=name,
                    directory=os.path.dirname(rel).strip("/"),
                    source_path=rel,
                    media_type=media_type_of(name),
                    db_size=st.st_size,
                    capture_local=local,
                    capture_utc=timestamp_to_utc(st.st_mtime),
                    capture_ts=st.st_mtime,
                    is_live=is_live,
                    time_source="file_mtime",
                )
            )
    assets.sort(key=lambda a: a.sort_key)
    if not assets:
        print("模拟源目录中没有符合条件的静态图片。")
        return 2
    estimate = estimate_selection(
        SelectionResult(assets=assets),
        target_root=dest,
        album_name=args.album,
        batch_size=args.batch_size,
        check_existing=True,
    )
    print("模拟传输：%d 张，%s，%d 批。" % (
        estimate.photo_count, format_bytes(estimate.required_bytes), estimate.batch_count
    ))
    if not args.yes:
        answer = input("确认执行？输入 yes 继续：").strip().lower()
        if answer not in ("yes", "y", "是"):
            print("已取消。")
            return 0
    run_id = run_id_now()
    configure_logging(os.path.join(dest, "_records", "logs", run_id + ".log"))
    records = RecordStore(
        target_root=dest,
        run_id=run_id,
        device_info=DeviceInfo(name="模拟设备", product_type="SIMULATOR", product_version="-"),
        album=args.album,
        date_start=args.date_from,
        date_end=args.date_to,
    )
    try:
        engine = TransferEngine(
            source=LocalFileSource(source),
            record_store=records,
            album_name=args.album,
            options=TransferOptions(
                target_root=dest,
                batch_size=args.batch_size,
                compute_sha256=False,
                retries=1,
                fail_fast=True,
                album_name=args.album,
            ),
            selection=SelectionResult(assets=assets),
            date_start_text=args.date_from,
            date_end_text=args.date_to,
        )
        summary = engine.run()
        print("完成：成功 %d，跳过 %d，失败 %d。" % (
            summary.transferred_count, summary.skipped_existing_count, summary.failed_count
        ))
        print("批次：%d 通过 / %d 失败" % (summary.batches_passed, summary.batches_failed))
        print("记录：%s" % os.path.join(dest, "_records"))
        return 0 if summary.status == "completed" else 1
    finally:
        records.close()


if __name__ == "__main__":
    sys.exit(main())
