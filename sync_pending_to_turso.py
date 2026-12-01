"""
sync_pending_to_turso.py
Pulls any pending book additions/updates/deletes recorded by book-store-advanced
(from the live API and/or local SQLite pending_turso_sync table) and syncs them
into external-book-search/bookstore.db and Turso Cloud (when TURSO_DATABASE_URL
and TURSO_AUTH_TOKEN are set).
"""

import json
import os
import sys
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
EXT_DIR = os.path.join(os.path.dirname(ROOT), "external-book-search")
DEFAULT_PROD_PENDING_URL = "https://book-store-advanced.vercel.app/api/sync/pending-books"


def fetch_remote_pending(url: str = DEFAULT_PROD_PENDING_URL):
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"Notice: Could not fetch remote pending books ({e})")
        return {"upserts": [], "deletes": []}


def main():
    sys.path.insert(0, ROOT)
    import database as store_db

    local_pending = store_db.get_pending_sync_books()
    remote_pending = fetch_remote_pending()

    upserts_by_id = {}
    deletes_set = set()

    for src in (local_pending, remote_pending):
        for b in src.get("upserts") or []:
            if b and b.get("book_id"):
                upserts_by_id[b["book_id"]] = b
                deletes_set.discard(b["book_id"])
        for bid in src.get("deletes") or []:
            if bid:
                upserts_by_id.pop(bid, None)
                deletes_set.add(bid)

    upserts = list(upserts_by_id.values())
    deletes = list(deletes_set)
    print(f"Found {len(upserts)} pending upserts and {len(deletes)} pending deletes.")

    if upserts or deletes:
        # 1. Sync into local book-store-advanced DB (and Turso if env vars are set)
        res_store = store_db.restore_pending_books(upserts=upserts, deletes=deletes)
        print("book-store-advanced sync:", res_store)

        # 2. Sync into external-book-search DB (and Turso if env vars are set)
        if os.path.isdir(EXT_DIR):
            sys.path.insert(0, EXT_DIR)
            import importlib
            ext_db = importlib.import_module("database")
            if ext_db is store_db:
                import importlib.util
                spec = importlib.util.spec_from_file_location("ext_database", os.path.join(EXT_DIR, "database.py"))
                ext_db = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(ext_db)
            res_ext = ext_db.import_books_sync(upserts=upserts, deletes=deletes)
            print("external-book-search sync:", res_ext)
    else:
        print("Nothing pending to sync.")


if __name__ == "__main__":
    main()
