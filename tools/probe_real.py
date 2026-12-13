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
        print("Connecting...")
        session = connect(pair_timeout=180)
        print("DEVICE:", session.info.display)
        print("ProductType:", session.info.product_type)
        print("iOS:", session.info.product_version)
        afc = session.open_afc()
        print("AFC: OK")
        st = afc.stat("/PhotoData/Photos.sqlite")
        print("Photos.sqlite size:", st.get("st_size"))
        print("DCIM exists:", afc.exists("/DCIM"))
        if afc.exists("/DCIM"):
            print("DCIM entries:", afc.listdir("/DCIM")[:10])

        db = PhotosDatabase.from_afc(
            afc,
            os.path.join(ROOT, ".cache"),
            on_status=lambda m: print("STATUS:", m),
            cache_key=session.info.udid,
        )
        print("SCHEMA:", db.schema_summary())
        albums = db.list_albums()
        print("ALBUM COUNT:", len(albums))
        for album in albums[:80]:
            print("ALBUM\t%s\t%s\t%s\t%s" % (album.pk, album.title, album.asset_count, album.kind))
    except Exception as exc:
        print("ERROR:", type(exc).__name__, exc)
        traceback.print_exc()
    finally:
        if db is not None:
            db.close()
        if session is not None:
            session.close()


if __name__ == "__main__":
    main()