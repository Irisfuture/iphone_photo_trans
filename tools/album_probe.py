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
    name = sys.argv[1] if len(sys.argv) > 1 else "五七"
    session = None
    db = None
    out = {"requested": name, "found": False, "albums": [], "assets": []}
    try:
        session = connect(pair_timeout=180)
        afc = session.open_afc()
        db = PhotosDatabase.from_afc(
            afc,
            os.path.join(ROOT, ".cache"),
            on_status=lambda m: print("STATUS:", m),
            cache_key=session.info.udid,
        )
        album = db.find_album(name)
        out["albums"] = [{"pk": a.pk, "title": a.title, "count": a.asset_count} for a in db.list_albums()]
        if album is None:
            out["error"] = "album not found"
        else:
            out["found"] = True
            out["album"] = {"pk": album.pk, "title": album.title, "count": album.asset_count}
            selection = db.get_assets(album.pk)
            out["stills"] = len(selection.assets)
            out["videos_skipped"] = selection.skipped_video_count
            out["live"] = selection.live_photo_count
            local = 0
            for asset in selection.assets:
                try:
                    exists = afc.exists(asset.source_path)
                except Exception as exc:
                    exists = "ERR:%s" % exc
                if exists is True:
                    local += 1
                out["assets"].append(
                    {
                        "filename": asset.filename,
                        "source_path": asset.source_path,
                        "size": asset.db_size,
                        "exists": exists,
                        "cloud_state": asset.cloud_state,
                        "time": str(asset.capture_local),
                        "lat": asset.latitude,
                        "lon": asset.longitude,
                        "live": asset.is_live,
                    }
                )
            out["local_count"] = local
        path = os.path.join(ROOT, ".album_probe.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        print("RESULT:", path)
        print("FOUND:", out.get("found"), "PK:", out.get("album", {}).get("pk"))
        print("STILLS:", out.get("stills"), "LOCAL:", out.get("local_count"), "VIDEOS:", out.get("videos_skipped"))
        for row in out.get("assets", []):
            print("ASSET", row["filename"], "exists=", row["exists"], "cloud=", row["cloud_state"],
                  "size=", row["size"], "path=", row["source_path"])
        return 0
    except Exception as exc:
        print("ERROR:", type(exc).__name__, exc)
        traceback.print_exc()
        return 1
    finally:
        if db is not None:
            db.close()
        if session is not None:
            session.close()


if __name__ == "__main__":
    sys.exit(main())