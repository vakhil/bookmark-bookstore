"""
migrate_to_neon.py
Migrates all tables and rows from Turso (or local bookstore.db) into Neon PostgreSQL.
Usage:
    DATABASE_URL="postgresql://..." python3 migrate_to_neon.py
"""

import os
import sqlite3
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)


def load_source_sqlite():
    """Dumps live Turso DB if turso CLI is available, else uses local bookstore.db."""
    dump_db = os.path.join(ROOT, "backups", "turso_latest_for_neon.db")
    os.makedirs(os.path.dirname(dump_db), exist_ok=True)
    try:
        sql_text = subprocess.check_output(["turso", "db", "shell", "bookstore", ".dump"], text=True, timeout=60)
        if os.path.exists(dump_db):
            os.remove(dump_db)
        conn = sqlite3.connect(dump_db)
        conn.executescript(sql_text)
        conn.close()
        print("Loaded fresh snapshot from live Turso database.")
        return dump_db
    except Exception as e:
        print(f"Notice: Could not dump live Turso ({e}); using local bookstore.db.")
        return os.path.join(ROOT, "bookstore.db")


def main():
    pg_url = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or (sys.argv[1] if len(sys.argv) > 1 else "")).strip()
    if not pg_url:
        print("ERROR: Set DATABASE_URL environment variable or pass it as first argument.")
        sys.exit(1)

    os.environ["DATABASE_URL"] = pg_url
    src_path = load_source_sqlite()

    import postgres_client
    import database

    # 1. Create schema & indexes in Neon
    pg_conn = postgres_client.connect(pg_url)
    pg_cur = pg_conn.cursor()

    schema_stmts = [
        """CREATE TABLE IF NOT EXISTS books (
            id SERIAL PRIMARY KEY,
            book_id TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            author TEXT DEFAULT '',
            genre TEXT DEFAULT '',
            simple_genre TEXT DEFAULT '',
            language TEXT DEFAULT 'English',
            rack INTEGER,
            column_num INTEGER,
            position INTEGER,
            location_english TEXT DEFAULT '',
            notes TEXT DEFAULT '',
            status TEXT DEFAULT 'Available',
            selling_price DOUBLE PRECISION,
            image_url TEXT DEFAULT '',
            summary TEXT DEFAULT '',
            is_external INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            unassigned_since TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS sales_transactions (
            id SERIAL PRIMARY KEY,
            transaction_ref TEXT UNIQUE NOT NULL,
            order_id TEXT DEFAULT '',
            book_id TEXT NOT NULL,
            title TEXT NOT NULL,
            author TEXT DEFAULT '',
            genre TEXT DEFAULT '',
            selling_price DOUBLE PRECISION,
            sold_at TEXT NOT NULL,
            sold_by TEXT DEFAULT 'Staff',
            notes TEXT DEFAULT '',
            status TEXT DEFAULT 'COMPLETED',
            synced_to_sheets INTEGER DEFAULT 0
        )""",
        """CREATE TABLE IF NOT EXISTS customer_orders (
            id SERIAL PRIMARY KEY,
            order_id TEXT UNIQUE NOT NULL,
            buyer_name TEXT DEFAULT '',
            buyer_phone TEXT DEFAULT '',
            total_amount DOUBLE PRECISION DEFAULT 0.0,
            created_at TEXT NOT NULL,
            status TEXT DEFAULT 'COMPLETED',
            notes TEXT DEFAULT '',
            sold_by TEXT DEFAULT 'Staff',
            synced_to_sheets INTEGER DEFAULT 0
        )""",
        "ALTER TABLE customer_orders ADD COLUMN IF NOT EXISTS synced_to_sheets INTEGER DEFAULT 0",
        """CREATE TABLE IF NOT EXISTS audit_log (
            id SERIAL PRIMARY KEY,
            action TEXT NOT NULL,
            book_id TEXT,
            before_data TEXT,
            after_data TEXT,
            timestamp TEXT NOT NULL,
            "user" TEXT DEFAULT 'Staff',
            notes TEXT DEFAULT ''
        )""",
        """CREATE TABLE IF NOT EXISTS sync_queue (
            id SERIAL PRIMARY KEY,
            operation TEXT NOT NULL,
            payload TEXT NOT NULL,
            created_at TEXT NOT NULL,
            synced INTEGER DEFAULT 0,
            synced_at TEXT,
            error TEXT,
            status TEXT DEFAULT 'PENDING',
            retry_count INTEGER DEFAULT 0
        )""",
        "ALTER TABLE sync_queue ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'PENDING'",
        "ALTER TABLE sync_queue ADD COLUMN IF NOT EXISTS retry_count INTEGER DEFAULT 0",
        """CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'staff',
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS saved_customers (
            id SERIAL PRIMARY KEY,
            customer_name TEXT NOT NULL,
            customer_phone TEXT NOT NULL,
            total_price DOUBLE PRECISION DEFAULT 0.0,
            notes TEXT DEFAULT '',
            status TEXT DEFAULT 'PENDING',
            order_id TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS user_profiles (
            id SERIAL PRIMARY KEY,
            phone TEXT UNIQUE NOT NULL,
            name TEXT DEFAULT '',
            total_spent DOUBLE PRECISION DEFAULT 0.0,
            total_orders INTEGER DEFAULT 0,
            last_order_id TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS pending_turso_sync (
            book_id TEXT PRIMARY KEY,
            action TEXT NOT NULL DEFAULT 'UPSERT',
            payload TEXT DEFAULT '{}',
            updated_at TEXT NOT NULL
        )"""
    ]
    for s in schema_stmts:
        pg_cur.execute(s)
    pg_conn.commit()

    # 2. Copy all tables from SQLite -> Neon
    sq_conn = sqlite3.connect(src_path)
    sq_conn.row_factory = sqlite3.Row

    tables_in_order = [
        ("books", "book_id"),
        ("sales_transactions", "transaction_ref"),
        ("customer_orders", "order_id"),
        ("audit_log", "id"),
        ("sync_queue", "id"),
        ("users", "username"),
        ("saved_customers", "id"),
        ("user_profiles", "phone"),
        ("pending_turso_sync", "book_id"),
    ]

    for tbl, conflict_col in tables_in_order:
        try:
            rows = sq_conn.execute(f"SELECT * FROM {tbl}").fetchall()
        except Exception:
            continue
        if not rows:
            print(f"{tbl}: 0 rows (skipped)")
            continue
        pg_cur.execute(f'SELECT COUNT(*) FROM "{tbl}"')
        existing_cnt = pg_cur.fetchone()[0]
        if existing_cnt >= len(rows):
            print(f"{tbl}: already has {existing_cnt} rows (skipped)")
            if "id" in list(rows[0].keys()):
                pg_cur.execute(f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), COALESCE((SELECT MAX(id) FROM {tbl}), 1))")
                pg_conn.commit()
            continue

        cols = list(rows[0].keys())
        col_list = ", ".join(f'"{c}"' for c in cols)

        # Multi-row INSERT VALUES is ~50x faster than executemany over high-latency connections
        batch_size = 250
        total_inserted = 0
        row_ph = "(" + ", ".join(["%s"] * len(cols)) + ")"
        for i in range(0, len(rows), batch_size):
            chunk = rows[i:i + batch_size]
            values_sql = ", ".join([row_ph] * len(chunk))
            flat_params = []
            for r in chunk:
                for c in cols:
                    flat_params.append(r[c])
            sql = f'INSERT INTO "{tbl}" ({col_list}) VALUES {values_sql} ON CONFLICT ("{conflict_col}") DO NOTHING'
            pg_cur._cur.execute(sql, tuple(flat_params))
            pg_conn.commit()
            total_inserted += len(chunk)
        print(f"{tbl}: migrated {total_inserted} rows")

        # Reset SERIAL sequence if table has `id`
        if "id" in cols:
            pg_cur.execute(f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), COALESCE((SELECT MAX(id) FROM {tbl}), 1))")
            pg_conn.commit()

    # 3. Create indexes
    index_stmts = [
        "CREATE INDEX IF NOT EXISTS idx_books_book_id ON books(book_id)",
        "CREATE INDEX IF NOT EXISTS idx_books_status ON books(status)",
        "CREATE INDEX IF NOT EXISTS idx_books_title ON books(title)",
        "CREATE INDEX IF NOT EXISTS idx_books_author ON books(author)",
        "CREATE INDEX IF NOT EXISTS idx_books_simple_genre ON books(simple_genre)",
        "CREATE INDEX IF NOT EXISTS idx_books_title_lower_status ON books(lower(trim(title)), status)",
        "CREATE INDEX IF NOT EXISTS idx_books_ext_status ON books(is_external, status)",
        "CREATE INDEX IF NOT EXISTS idx_books_rack_col_pos ON books(rack, column_num, position)",
        "CREATE INDEX IF NOT EXISTS idx_books_sgenre_lower ON books(lower(simple_genre), is_external, status)",
        "CREATE INDEX IF NOT EXISTS idx_st_order_id ON sales_transactions(order_id)",
        "CREATE INDEX IF NOT EXISTS idx_st_book_id ON sales_transactions(book_id)",
        "CREATE INDEX IF NOT EXISTS idx_st_id_desc ON sales_transactions(id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_st_status ON sales_transactions(status)",
        "CREATE INDEX IF NOT EXISTS idx_co_order_id ON customer_orders(order_id)",
        "CREATE INDEX IF NOT EXISTS idx_co_phone ON customer_orders(buyer_phone)",
        "CREATE INDEX IF NOT EXISTS idx_co_created_at ON customer_orders(created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_audit_book_id_desc ON audit_log(book_id, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_audit_id_desc ON audit_log(id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_sc_status ON saved_customers(status)",
        "CREATE INDEX IF NOT EXISTS idx_sc_phone ON saved_customers(customer_phone)",
        "CREATE INDEX IF NOT EXISTS idx_sc_created_at ON saved_customers(created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_up_phone ON user_profiles(phone)"
    ]
    for idx_sql in index_stmts:
        pg_cur.execute(idx_sql)
    pg_cur.execute("ANALYZE")
    pg_conn.commit()
    pg_conn.close()
    sq_conn.close()
    print("Neon migration & indexing complete!")


if __name__ == "__main__":
    main()
