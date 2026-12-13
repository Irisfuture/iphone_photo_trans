import json
import os
import sys
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from iphone_photo_transfer.device import connect
from iphone_photo_transfer.photos_db import PhotosDatabase


def main():
    session = None
    db = None
    try:
        session = connect(pair_timeout=180)
        afc = session.open_afc()
        print("DEVICE:", session.info.display)
        db = PhotosDatabase.from_afc(
            afc,
            os.path.join(ROOT, ".cache"),
            on_status=lambda m: print("STATUS:", m),
            cache_key=session.info.udid,
        )
        report = []
        for album in db.list_albums():
            if album.kind != 2 or album.asset_count <= 0:
                continue
            selection = db.get_assets(album.pk)
            if not selection.assets:
                continue
            if len(selection.assets) > 12:
                continue
            rows = []
            local = 0
            for asset in selection.assets:
                try:
                    exists = afc.exists(asset.source_path)
                except Exception as exc:
                    exists = "ERR:%s" % exc
                if exists is True:
                    local += 1
                rows.append(
                    {
                        "filename": asset.filename,
                        "source_path": asset.source_path,
                        "size": asset.db_size,
                        "exists": exists,
                        "cloud_state": asset.cloud_state,
                        "lat": asset.latitude,
                        "lon": asset.longitude,
                        "live": asset.is_live,
                        "time": str(asset.capture_local),
                    }
                )
            report.append(
                {
                    "pk": album.pk,
                    "title": album.title,
                    "asset_count": album.asset_count,
                    "stills": len(selection.assets),
                    "local": local,
                    "videos_skipped": selection.skipped_video_count,
                    "assets": rows,
                }
            )
        report.sort(key=lambda r: (0 if r["local"] > 0 else 1, r["stills"], r["pk"]))
        with open(os.path.join(ROOT, ".local_report.json"), "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        for item in report:
            print(
                "ALBUM pk=%s title=%r stills=%d local=%d videos=%d"
                % (item["pk"], item["title"], item["stills"], item["local"], item["videos_skipped"])
            )
            for row in item["assets"]:
                print(
                    "  %s exists=%s cloud=%s size=%s time=%s path=%s"
                    % (
                        row["filename"],
                        row["exists"],
                        row["cloud_state"],
                        row["size"],
                        row["time"],
                        row["source_path"],
                    )
                )
        # 额外检查目标文件所在目录
        try:
            print("DCIM/109APPLE exists:", afc.exists("/DCIM/109APPLE"))
            if afc.exists("/DCIM/109APPLE"):
                names = afc.listdir("/DCIM/109APPLE")
                print("109APPLE entries:", names[:20], "... total", len(names))
        except Exception as exc:
            print("109APPLE check failed:", exc)
    except Exception as exc:
        print("ERROR:", type(exc).__name__, exc)
        traceback.print_exc()
        return 1
    finally:
        if db is not None:
            db.close()
        if session is not None:
            session.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())