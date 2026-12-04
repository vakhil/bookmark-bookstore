"""
Vercel Serverless Function entry point.
Implements standard WSGI interface supported by @vercel/python runtime.
Zero third-party dependencies - 100% Python Standard Library.
"""

import os
import sys
import json
import urllib.parse
import csv
import io

# Ensure parent directory is in sys.path
root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import database
import search_engine
import export_manager
import ocr_engine
import advisor_engine
from datetime import datetime

# Prime search engine cache on serverless cold-boot (skip blocking schema checks when Neon/Turso is configured)
try:
    has_pg = bool((os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or "").strip())
    has_turso = bool(os.environ.get("TURSO_DATABASE_URL", "").strip() and os.environ.get("TURSO_AUTH_TOKEN", "").strip())
    if not (has_pg or has_turso):
        database.ensure_database_ready()
    search_engine.get_all_books_cached()
except Exception as e:
    print(f"Serverless DB init notice: {e}")

def json_response(start_response, data, status_code=200, cache_control=None):
    status_text = f"{status_code} OK" if status_code == 200 else f"{status_code} Error"
    if status_code == 404:
        status_text = "404 Not Found"
    elif status_code == 400:
        status_text = "400 Bad Request"
    elif status_code == 500:
        status_text = "500 Internal Server Error"

    cc = cache_control or "no-cache, no-store, must-revalidate"
    body = json.dumps(data, default=str).encode("utf-8")
    headers = [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Access-Control-Allow-Origin", "*"),
        ("Access-Control-Allow-Methods", "GET, POST, OPTIONS, PUT, DELETE"),
        ("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Requested-With"),
        ("Cache-Control", cc)
    ]
    start_response(status_text, headers)
    return [body]

def read_json_body(environ):
    try:
        content_length = int(environ.get("CONTENT_LENGTH", 0))
    except (ValueError, TypeError):
        content_length = 0
    if content_length > 0:
        wsgi_input = environ.get("wsgi.input")
        if wsgi_input:
            data = wsgi_input.read(content_length)
            try:
                return json.loads(data.decode("utf-8"))
            except Exception:
                return {}
    return {}

def _app_dispatch(environ, start_response):
    """Internal WSGI request dispatcher."""
    method = environ.get("REQUEST_METHOD", "GET").upper()
    query_string = environ.get("QUERY_STRING", "")
    query_params = urllib.parse.parse_qs(query_string)

    # Resolve accurate API path
    path = query_params.get("__path__", [""])[0]
    if not path or path == "/api/index.py":
        raw = environ.get("RAW_URI") or environ.get("REQUEST_URI") or environ.get("HTTP_X_MATCHED_PATH", "")
        if raw:
            path = urllib.parse.urlparse(raw).path
    if not path or path == "/api/index.py":
        path = environ.get("PATH_INFO", "")

    # 1. CORS Preflight
    if method == "OPTIONS":
        headers = [
            ("Access-Control-Allow-Origin", "*"),
            ("Access-Control-Allow-Methods", "GET, POST, OPTIONS, PUT, DELETE"),
            ("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Requested-With"),
            ("Content-Length", "0")
        ]
        start_response("200 OK", headers)
        return [b""]

    # 2. GET Endpoints
    if method == "GET":
        if path == "/api/stats":
            stats = database.get_inventory_stats()
            sync_info = {"active": False, "mode": "local_database", "pending_changes": 0}
            return json_response(start_response, {"stats": stats, "sync": sync_info})

        elif path == "/api/search":
            q = query_params.get("q", [""])[0]
            stype = query_params.get("type", ["title"])[0]
            include_sold = query_params.get("include_sold", ["false"])[0].lower() in ("true", "1")
            limit = int(query_params.get("limit", [80])[0])
            results = search_engine.search_books(q, search_type=stype, include_sold=include_sold, limit=limit)
            return json_response(start_response, results)

        elif path == "/api/search/index":
            items = search_engine.get_compact_search_index()
            return json_response(start_response, {"items": items, "count": len(items)})

        elif path == "/api/unassigned":
            q = query_params.get("q", [""])[0]
            limit = int(query_params.get("limit", [200])[0])
            offset = int(query_params.get("offset", [0])[0])
            unassigned_data = database.get_unassigned_books(query=q, limit=limit, offset=offset)
            return json_response(start_response, unassigned_data)

        elif path == "/api/sales":
            limit = int(query_params.get("limit", [100])[0])
            sales = database.get_recent_sales(limit=limit)
            return json_response(start_response, {"sales": sales})

        elif path in ("/api/transactions", "/api/transactions/list"):
            limit = int(query_params.get("limit", [100])[0])
            txs = database.get_transactions(limit=limit)
            return json_response(start_response, {"transactions": txs})

        elif path == "/api/audit":
            bid = query_params.get("book_id", [None])[0]
            limit = int(query_params.get("limit", [100])[0])
            logs = database.get_audit_history(book_id=bid, limit=limit)
            return json_response(start_response, {"audit_logs": logs})

        elif path == "/api/sync/status":
            return json_response(start_response, {"connected": False, "pending_count": 0, "mode": "local_database"})

        elif path == "/api/customers/saved":
            status_filter = query_params.get("status", [None])[0]
            q = query_params.get("q", [""])[0]
            customers = database.get_saved_customers(status=status_filter, query=q)
            return json_response(start_response, {"success": True, "customers": customers})

        elif path == "/api/genres":
            dist = database.get_genre_distribution()
            return json_response(start_response, {"genres": dist})

        elif path == "/api/locations/random-empty":
            count = 1
            try:
                count = max(1, min(100, int(query_params.get("count", ["1"])[0])))
            except Exception:
                pass
            locs = database.get_random_empty_locations(count=count)
            return json_response(start_response, {"locations": locs})

        elif path == "/api/books/by-genre":
            genre = query_params.get("genre", [""])[0]
            avail_only = query_params.get("available_only", ["true"])[0].lower() in ("true", "1")
            limit = int(query_params.get("limit", [500])[0])
            raw_books = database.get_books_by_genre(genre, available_only=avail_only, limit=limit)
            grouped = search_engine.group_physical_copies(raw_books)
            return json_response(start_response, {"genre": genre, "total_books": len(grouped), "books": grouped})

        elif path == "/api/books/cover":
            title = query_params.get("title", [""])[0]
            author = query_params.get("author", [""])[0]
            cover_url = database.get_or_fetch_book_cover(title, author)
            return json_response(start_response, {"title": title, "cover_url": cover_url})

        elif path == "/api/books/summary":
            title = query_params.get("title", [""])[0]
            author = query_params.get("author", [""])[0]
            book_id = query_params.get("book_id", [""])[0]
            summary = advisor_engine.get_book_summary(title=title, author=author, book_id=book_id)
            return json_response(start_response, {"title": title, "book_id": book_id, "summary": summary}, cache_control="no-cache, no-store, must-revalidate")

        elif path == "/api/books/suggest-genre":
            title = query_params.get("title", [""])[0]
            author = query_params.get("author", [""])[0]
            suggested = ocr_engine.predict_genre_with_llm(title, author)
            return json_response(start_response, {"title": title, "author": author, "genre": suggested})

        elif path == "/api/sync/pending-books":
            res = database.get_pending_sync_books()
            return json_response(start_response, res)

        elif path == "/api/racks/versions":
            rack = query_params.get("rack", [""])[0]
            res = database.get_rack_versions(rack)
            return json_response(start_response, res, status=200 if not res.get("error") else 400)

        elif path == "/api/config/google-key":
            key = ocr_engine.get_google_api_key()
            # Security: Never expose raw API key to the client
            return json_response(start_response, {"has_key": bool(key), "ai_status": "active" if bool(key) else "inactive"})

        elif path in ("/api/export/xlsx", "/api/export/excel"):
            xlsx_bytes = export_manager.generate_database_xlsx()
            filename = f"Bookstore_Database_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
            headers = [
                ("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                ("Content-Disposition", f'attachment; filename="{filename}"'),
                ("Access-Control-Allow-Origin", "*"),
                ("Content-Length", str(len(xlsx_bytes)))
            ]
            start_response("200 OK", headers)
            return [xlsx_bytes]

        elif path in ("/api/export/csv", "/api/export/inventory.csv"):
            csv_bytes = export_manager.generate_inventory_csv()
            filename = f"Bookstore_Inventory_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
            headers = [
                ("Content-Type", "text/csv; charset=utf-8"),
                ("Content-Disposition", f'attachment; filename="{filename}"'),
                ("Access-Control-Allow-Origin", "*"),
                ("Content-Length", str(len(csv_bytes)))
            ]
            start_response("200 OK", headers)
            return [csv_bytes]

        elif path == "/api/export/sales.csv":
            phone = query_params.get("phone", [None])[0]
            csv_bytes = export_manager.generate_sales_csv(phone=phone)
            suffix = f"_{phone}" if phone else ""
            filename = f"Sales_Stats{suffix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
            headers = [
                ("Content-Type", "text/csv; charset=utf-8"),
                ("Content-Disposition", f'attachment; filename="{filename}"'),
                ("Access-Control-Allow-Origin", "*"),
                ("Content-Length", str(len(csv_bytes)))
            ]
            start_response("200 OK", headers)
            return [csv_bytes]

        elif path in ("/api/export/phone.xlsx", "/api/export/customer.xlsx"):
            phone = query_params.get("phone", [""])[0]
            if not phone:
                return json_response(start_response, {"error": "phone query param required"}, 400)
            xlsx_bytes = export_manager.generate_phone_statement_xlsx(phone=phone)
            clean_phone = "".join(filter(str.isdigit, str(phone)))
            filename = f"Customer_Statement_{clean_phone}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
            headers = [
                ("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                ("Content-Disposition", f'attachment; filename="{filename}"'),
                ("Access-Control-Allow-Origin", "*"),
                ("Content-Length", str(len(xlsx_bytes)))
            ]
            start_response("200 OK", headers)
            return [xlsx_bytes]

    # 3. POST Endpoints
    elif method == "POST":
        body = read_json_body(environ)

        # Authentication: Login & Logout
        if path == "/api/auth/login":
            username = body.get("username", "")
            password = body.get("password", "")
            user = database.authenticate_user(username, password)
            if user:
                # Generate a session token
                import hashlib
                token = hashlib.sha256(f"{user['username']}_{user['role']}_secret_salt_2026".encode("utf-8")).hexdigest()
                return json_response(start_response, {
                    "success": True,
                    "token": token,
                    "user": user
                })
            return json_response(start_response, {"success": False, "error": "Invalid username or password. Default is admin / admin."}, 401)

        elif path == "/api/auth/logout":
            return json_response(start_response, {"success": True, "message": "Logged out successfully"})

        elif path == "/api/books/add":
            title = body.get("title", "").strip()
            author = body.get("author", "").strip()
            genre = body.get("genre", "").strip()
            language = body.get("language", "English").strip()
            notes = body.get("notes", "").strip()
            rack = body.get("rack", "").strip()
            column_num = body.get("column_num", "").strip()
            position = body.get("position", "").strip()

            if not title:
                return json_response(start_response, {"error": "Book title is required."}, 400)

            book = database.add_book(
                title=title, author=author, genre=genre, language=language,
                notes=notes, rack=rack, column_num=column_num, position=position
            )
            return json_response(start_response, {"success": True, "book": book})

        elif path == "/api/books/scan-rack-video":
            frames = body.get("frames", [])
            rack_num = str(body.get("rack_number") or body.get("rack") or "40000").strip() or "40000"
            column_hint = body.get("column_hint")
            known_titles = body.get("known_titles") or []
            audio_clip = body.get("audio_clip")
            if not frames or not isinstance(frames, list):
                return json_response(start_response, {"error": "Video frames are required."}, status=400)
            google_key = body.get("google_api_key", None)
            books = ocr_engine.scan_rack_video_frames(
                frames=frames,
                rack_number=rack_num,
                google_api_key=google_key,
                column_hint=column_hint,
                known_titles=known_titles,
                audio_clip=audio_clip
            )
            return json_response(start_response, {"success": True, "rack": rack_num, "books": books, "count": len(books)})

        elif path == "/api/racks/archive-version":
            rack = body.get("rack") or body.get("rack_number") or ""
            notes = body.get("notes", "")
            res = database.archive_rack_version(rack, notes=notes)
            return json_response(start_response, res, status=200 if not res.get("error") else 400)

        elif path == "/api/racks/revert-version":
            rack = body.get("rack") or body.get("rack_number") or ""
            version_num = body.get("version_num")
            if version_num is None:
                return json_response(start_response, {"error": "version_num is required."}, status=400)
            res = database.revert_rack_version(rack, int(version_num))
            return json_response(start_response, res, status=200 if not res.get("error") else 400)

        elif path in ("/api/books/bulk", "/api/books/batch-a", "/api/books/batch-b"):
            books_list = body.get("books", [])
            if not books_list:
                return json_response(start_response, {"error": "No books provided in batch."}, 400)
            res = database.add_books_batch(books_list, user="Staff")
            return json_response(start_response, res)

        elif path == "/api/books/assign-location":
            book_id = body.get("book_id", "")
            rack = body.get("rack", "")
            column_num = body.get("column_num", "")
            position = body.get("position", "")
            notes = body.get("notes")

            if not book_id:
                return json_response(start_response, {"error": "Book ID is required."}, 400)

            res = database.assign_location(book_id, rack, column_num, position, notes)
            if "error" in res:
                return json_response(start_response, res, 404)
            return json_response(start_response, {"success": True, "book": res})

        elif path == "/api/books/assign-location-bulk":
            assignments = body.get("assignments", [])
            if not assignments:
                return json_response(start_response, {"error": "No assignments provided."}, 400)
            res = database.assign_location_bulk(assignments)
            return json_response(start_response, res)

        elif path == "/api/books/delete":
            book_id = body.get("book_id", "")
            if not book_id:
                return json_response(start_response, {"error": "Book ID is required to delete."}, 400)
            res = database.delete_book(book_id)
            if "error" in res:
                return json_response(start_response, res, 404)
            return json_response(start_response, res)

        elif path == "/api/books/delete-bulk":
            book_ids = body.get("book_ids", [])
            if not book_ids:
                return json_response(start_response, {"error": "No book IDs provided."}, 400)
            res = database.delete_books_bulk(book_ids)
            return json_response(start_response, res)

        elif path in ("/api/books/sell", "/api/books/sell-bulk", "/api/sales/manual", "/api/books/sell-manual"):
            buyer_name = body.get("buyer_name", "")
            buyer_phone = body.get("buyer_phone") or body.get("phone") or body.get("mobile_number", "")
            total_amount = body.get("total_amount")

            # Direct Manual Sale support (book without cart/inventory selection)
            if path in ("/api/sales/manual", "/api/books/sell-manual") or (body.get("is_manual") and body.get("title")):
                title = body.get("title", "")
                selling_price = body.get("selling_price") if body.get("selling_price") is not None else body.get("price")
                author = body.get("author", "Custom / Manual")
                genre = body.get("genre", "")
                notes = body.get("notes", "")
                user = body.get("user", "Staff")

                if not title:
                    return json_response(start_response, {"error": "Book title or name is required."}, 400)
                if selling_price is None or str(selling_price).strip() == "":
                    return json_response(start_response, {"error": "Selling price is required."}, 400)

                try:
                    price_val = float(selling_price)
                except (ValueError, TypeError):
                    return json_response(start_response, {"error": "Invalid selling price format."}, 400)

                res = database.record_manual_sale(
                    title=title,
                    selling_price=price_val,
                    author=author,
                    genre=genre,
                    buyer_name=buyer_name,
                    buyer_phone=buyer_phone,
                    notes=notes,
                    user=user
                )
                if "error" in res and not res.get("success"):
                    return json_response(start_response, res, 400)
                return json_response(start_response, res)

            # Multi-book bulk sale support
            if body.get("books") and isinstance(body.get("books"), list):
                res = database.sell_books_bulk(
                    items=body["books"],
                    buyer_name=buyer_name,
                    buyer_phone=buyer_phone,
                    total_amount=total_amount,
                    user=body.get("user", "Staff"),
                    shared_notes=body.get("notes", "")
                )
                if "error" in res and not res.get("success"):
                    return json_response(start_response, res, 400)
                return json_response(start_response, res)

            # Single book sale support
            book_id = body.get("book_id", "")
            selling_price = body.get("selling_price")
            notes = body.get("notes", "")

            if not book_id:
                return json_response(start_response, {"error": "Book ID is required to sell."}, 400)

            price_val = None
            if selling_price is not None and str(selling_price).strip() != "":
                try:
                    price_val = float(selling_price)
                except ValueError:
                    return json_response(start_response, {"error": "Invalid selling price format."}, 400)

            res = database.sell_book(
                book_id,
                selling_price=price_val,
                buyer_name=buyer_name,
                buyer_phone=buyer_phone,
                notes=notes
            )
            if "error" in res:
                return json_response(start_response, res, 400)
            return json_response(start_response, res)

        elif path in ("/api/books/revert-sale", "/api/books/repay", "/api/books/refund", "/api/books/cancel-sale", "/api/books/return"):
            book_id = body.get("book_id", "")
            if not book_id:
                return json_response(start_response, {"error": "Book ID is required."}, 400)
            notes = body.get("notes", "")
            position_mode = body.get("position_mode", "previous")
            rack = body.get("rack")
            column_num = body.get("column_num")
            position = body.get("position")
            refund_amount = body.get("refund_amount")
            res = database.revert_sale(
                book_id=book_id,
                notes=notes,
                position_mode=position_mode,
                rack=rack,
                column_num=column_num,
                position=position,
                refund_amount=refund_amount
            )
            return json_response(start_response, res)

        elif path in ("/api/transactions/revert", "/api/transactions/return"):
            order_id = body.get("order_id", "")
            if not order_id:
                return json_response(start_response, {"error": "Order ID is required."}, 400)
            res = database.revert_transaction(
                order_id=order_id,
                user=body.get("user", "Staff"),
                notes=body.get("notes", "")
            )
            if "error" in res:
                return json_response(start_response, res, 400)
            return json_response(start_response, res)

        elif path in ("/api/transactions/redo", "/api/transactions/resell"):
            order_id = body.get("order_id", "")
            if not order_id:
                return json_response(start_response, {"error": "Order ID is required."}, 400)
            res = database.redo_transaction(
                order_id=order_id,
                user=body.get("user", "Staff"),
                notes=body.get("notes", "")
            )
            if "error" in res:
                return json_response(start_response, res, 400)
            return json_response(start_response, res)

        elif path in ("/api/transactions/cancel", "/api/transactions/delete"):
            order_id = body.get("order_id", "")
            if not order_id:
                return json_response(start_response, {"error": "Order ID is required."}, 400)
            res = database.delete_transaction(
                order_id=order_id,
                user=body.get("user", "Staff")
            )
            if "error" in res:
                return json_response(start_response, res, 400)
            return json_response(start_response, res)

        elif path == "/api/books/update-payment":
            book_id = body.get("book_id", "")
            selling_price = body.get("selling_price")
            if not book_id:
                return json_response(start_response, {"error": "Book ID is required."}, 400)
            if selling_price is None or selling_price == "":
                return json_response(start_response, {"error": "Selling price is required."}, 400)
            notes = body.get("notes", "")
            res = database.update_sale_payment(book_id, selling_price=selling_price, notes=notes)
            if "error" in res:
                return json_response(start_response, res, 400)
            return json_response(start_response, res)

        elif path == "/api/books/update":
            book_id = body.get("book_id", "")
            if not book_id:
                return json_response(start_response, {"error": "Book ID is required."}, 400)
            res = database.update_book_metadata(
                book_id=book_id,
                title=body.get("title"),
                author=body.get("author"),
                genre=body.get("genre"),
                language=body.get("language"),
                rack=body.get("rack"),
                column_num=body.get("column_num"),
                position=body.get("position"),
                notes=body.get("notes"),
                status=body.get("status"),
                selling_price=body.get("selling_price")
            )
            if "error" in res:
                return json_response(start_response, res, 400)
            return json_response(start_response, {"success": True, "book": res})

        elif path == "/api/ask-recommendations":
            q = body.get("question", "")
            result = search_engine.ask_recommendations(q)
            return json_response(start_response, result)

        elif path == "/api/books/ocr-extract":
            raw_text = body.get("raw_text", "")
            image_data = body.get("image_data", "")
            is_spine_mode = body.get("spine_mode", False) or body.get("multiple", False)
            batch_hashes = body.get("batch_hashes", [])
            google_key = body.get("google_api_key", None)
            engine = body.get("engine", "gemini")
            img_hash = ocr_engine.compute_image_hash(image_data) if image_data else ""

            if is_spine_mode:
                clusters = []
                current_cluster = []
                for line in raw_text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("---") or line.startswith("Book"):
                        if current_cluster:
                            clusters.append("\n".join(current_cluster))
                            current_cluster = []
                    else:
                        current_cluster.append(line)
                if current_cluster:
                    clusters.append("\n".join(current_cluster))
                if not clusters:
                    clusters = [raw_text] if raw_text.strip() else []

                candidates = ocr_engine.detect_multiple_books_in_image(
                    clusters, batch_image_hashes=batch_hashes, current_image_hash=img_hash,
                    image_data=image_data, google_api_key=google_key, engine=engine
                )
                return json_response(start_response, {"candidates": candidates, "image_hash": img_hash})
            else:
                cand = ocr_engine.extract_candidates_from_text(
                    raw_text, image_data=image_data, google_api_key=google_key, engine=engine
                )
                cand["image_hash"] = img_hash
                return json_response(start_response, cand)

        # Photo Scanning for Cart / Selling (Upload a photo of books being sold)
        elif path == "/api/cart/scan-photo":
            image_data = body.get("image_data", "")
            if not image_data:
                return json_response(start_response, {"error": "Image data is required."}, status=400)
            google_key = body.get("google_api_key", None)
            books = ocr_engine.scan_books_from_photo(image_data=image_data, google_api_key=google_key)
            return json_response(start_response, {"success": True, "books": books, "count": len(books)})

        # Saved Customers (Collect phone number, name & total price first, attach photo later)
        elif path == "/api/customers/saved":
            name = body.get("name") or body.get("customer_name") or ""
            phone = body.get("phone") or body.get("customer_phone") or ""
            total_price = body.get("total_price") if body.get("total_price") is not None else body.get("price")
            notes = body.get("notes", "")
            res = database.save_customer_profile(name=name, phone=phone, total_price=total_price, notes=notes)
            if "error" in res:
                return json_response(start_response, res, status=400)
            return json_response(start_response, res)

        elif path == "/api/customers/saved/delete":
            cid = body.get("id") or body.get("customer_id")
            if not cid:
                return json_response(start_response, {"error": "Customer ID is required."}, status=400)
            res = database.delete_saved_customer(int(cid))
            return json_response(start_response, res)

        # Photo Sell Workflow (Sell books identified from photo, remove 1 location for internal books, ignore missing)
        elif path == "/api/cart/sell-photo-books":
            items = body.get("books", [])
            buyer_name = body.get("buyer_name", "")
            buyer_phone = body.get("buyer_phone") or body.get("phone", "")
            total_amount = body.get("total_amount")
            notes = body.get("notes", "")
            user = body.get("user", "Staff")
            saved_customer_id = body.get("saved_customer_id")

            if not items:
                return json_response(start_response, {"error": "No books provided in photo sale."}, status=400)

            res = database.sell_photo_scanned_books(
                items=items,
                buyer_name=buyer_name,
                buyer_phone=buyer_phone,
                total_amount=total_amount,
                user=user,
                notes=notes,
                saved_customer_id=saved_customer_id
            )
            if "error" in res:
                return json_response(start_response, res, status=400)
            else:
                return json_response(start_response, res)

        elif path == "/api/sync/restore-pending":
            upserts = body.get("upserts", [])
            deletes = body.get("deletes", [])
            res = database.restore_pending_books(upserts=upserts, deletes=deletes)
            return json_response(start_response, res)

        elif path == "/api/sync/trigger":
            res = sheets_sync.process_outbox_queue()
            return json_response(start_response, res)

        elif path == "/api/sync/backup":
            backup_file = sheets_sync.create_local_backup()
            return json_response(start_response, {"success": True, "backup_file": backup_file})

        elif path == "/api/sync/config":
            cfg = sheets_sync.load_config()
            if "apps_script_url" in body:
                cfg["apps_script_url"] = body["apps_script_url"].strip()
            if "api_key" in body:
                cfg["api_key"] = body["api_key"].strip()
            sheets_sync.save_config(cfg)
            safe_cfg = dict(cfg)
            if safe_cfg.get("api_key"):
                safe_cfg["api_key"] = "••••••••"
            return json_response(start_response, {"success": True, "config": safe_cfg})

        elif path == "/api/sync/pull-sheet":
            live_csv = sheets_sync.fetch_live_sheet_csv()
            if not live_csv:
                return json_response(start_response, {"success": False, "error": "Could not fetch Google Sheet CSV."}, 500)
            csv_path = database.SEED_CSV_PATH
            with open(csv_path, "w", encoding="utf-8") as f:
                f.write(live_csv)
            database.init_database(force_reseed=True)
            stats = database.get_inventory_stats()
            return json_response(start_response, {"success": True, "stats": stats})

    return json_response(start_response, {"error": "Not Found", "path": path}, 404)

def app(environ, start_response):
    """Main WSGI entry point for Vercel Serverless Functions with comprehensive error handling."""
    try:
        return _app_dispatch(environ, start_response)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return json_response(start_response, {
            "success": False,
            "error": f"Server error: {str(e)}"
        }, 500)

# Expose both app and handler for Vercel
handler = app
