"""
Enhanced OCR and book candidate extraction engine with Google Vision & Multimodal AI.
Supports:
  1. Google Cloud Vision API (TEXT_DETECTION / DOCUMENT_TEXT_DETECTION)
  2. Google Gemini Multimodal Vision API (book spine & multi-shelf intelligence)
  3. Real-time Video Frame OCR Analysis
  4. Catalog-guided N-Gram & fuzzy matching across 2,688 store titles
  5. Multi-book spine/stack segmentation (Workflow B)
  6. Duplicate image detection in batches (Req 1.5)
"""

import os
import re
import json
import base64
import hashlib
import urllib.request
import urllib.error
from typing import Dict, List, Any, Optional, Tuple
import database
import search_engine

CONFIG_FILE = os.path.join(os.path.dirname(__file__), "google_config.json")

def is_valid_google_key(key: Optional[str]) -> bool:
    """Checks whether an API key is non-empty and valid length."""
    if not key:
        return False
    k = key.strip()
    return len(k) >= 15

def get_google_api_key() -> str:
    """Gets Google API key from server-side config file or environment."""
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                cand = (data.get("google_api_key") or "").strip()
                if is_valid_google_key(cand):
                    return cand
        except Exception:
            pass
    env_key = (os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")).strip()
    if is_valid_google_key(env_key):
        return env_key
    return ""

AUTHOR_PREFIXES = ["by", "edited by", "author:", "written by", "translated by", "compiled by"]

PUBLISHER_NAMES = {
    "harper business", "harperbusiness", "harper collins", "harpercollins", "penguin", "penguin books",
    "random house", "simon & schuster", "simon and schuster", "vintage", "bloomsbury", "tor",
    "ballantine", "wiley", "o'reilly", "broadway books", "anchor books", "crown publishing",
    "crown", "hachette", "macmillan", "knopf", "berkley", "bantam", "riverhead", "picador",
    "st. martin's press", "scholastic", "oxford university press", "cambridge university press",
    "routledge", "springer", "pearson", "mcgraw-hill", "mit press", "harvard business review",
    "hbr press", "hyperion", "hodder & stoughton", "canongate", "atlantic books", "headline"
}

COVER_NOISE_WORDS = {
    "a novel", "the #1 new york times bestseller", "new york times bestseller", "#1 new york times bestseller",
    "bestseller", "the sunday times bestseller", "sunday times bestseller", "a memoir", "stories",
    "international bestseller", "#1 international bestseller", "national bestseller", "#1 national bestseller",
    "wall street journal bestseller", "#1 wall street journal bestseller", "usa today bestseller",
    "exclusive edition", "special edition", "foreword by", "introduction by", "preface by",
    "with a new afterword", "with a new introduction", "pulitzer prize winner", "now a major motion picture",
    "over 1 million copies sold", "over 2 million copies sold", "million-copy bestseller", "expanded edition",
    "updated edition", "anniversary edition", "revised edition", "collector's edition"
}

def is_garbage_line(line: str) -> bool:
    """Detects if an OCR line is meaningless noise, barcode, blurb, or non-book text."""
    line_clean = line.strip()
    if len(line_clean) < 3:
        return True
    
    # 1. Letter-to-character ratio
    letters = [c for c in line_clean if c.isalpha()]
    if len(letters) < 3 or (len(letters) / len(line_clean) < 0.60):
        return True

    # 2. Fragmented noise (e.g. '4 fa', '1 z Wii', 'ii Bl QQ', '474 Ih 3')
    tokens = line_clean.split()
    single_char_tokens = [t for t in tokens if len(t) <= 1 or (len(t) == 2 and t.lower() not in {"in", "on", "at", "to", "by", "of", "an", "as", "is", "it", "no", "we", "he", "or"})]
    if len(tokens) >= 2 and (len(single_char_tokens) / len(tokens) >= 0.5):
        return True

    # 3. Quotes and review blurbs
    if line_clean.startswith(('"', "'", "“", "”", "‘", "’")) or line_clean.endswith(('"', "'", "“", "”", "‘", "’")):
        return True
    if line_clean.startswith("- ") or line_clean.startswith("— "):
        return True
    if any(q in line_clean.lower() for q in ['" -', '“ -', '” -', " - cal", " - james", "fascinating", "praise for", "must-read", "brilliant"]):
        return True

    # 4. URLs, ISBN, barcodes
    if any(p in line_clean.lower() for p in ["http", "www.", ".com", ".org", "isbn", "978-", "barcode"]):
        return True

    # 5. Publisher names & known badges
    lower = line_clean.lower().strip()
    if lower in COVER_NOISE_WORDS or lower in PUBLISHER_NAMES:
        return True
    for badge in COVER_NOISE_WORDS:
        if badge in lower and len(lower) < len(badge) + 10:
            return True
    for pub in PUBLISHER_NAMES:
        if lower == pub or lower.startswith(pub + " ") or lower.endswith(" " + pub):
            return True

    return False

def compute_image_hash(image_data_or_b64: str) -> str:
    """Computes a SHA256 digest of image content to detect accidental duplicate captures."""
    if not image_data_or_b64:
        return ""
    if "," in image_data_or_b64:
        image_data_or_b64 = image_data_or_b64.split(",", 1)[1]
    return hashlib.sha256(image_data_or_b64.encode("utf-8")).hexdigest()[:16]

def clean_ocr_line(line: str) -> str:
    """Removes special characters and noise from OCR line."""
    cleaned = re.sub(r"[^\w\s\-\':\.,]", " ", line).strip()
    return " ".join(cleaned.split())

def call_google_cloud_vision(image_b64: str, api_key: str) -> Optional[List[str]]:
    """
    Calls Google Cloud Vision API (TEXT_DETECTION) to extract visible text lines.
    """
    if "," in image_b64:
        image_b64 = image_b64.split(",", 1)[1]

    url = f"https://vision.googleapis.com/v1/images:annotate?key={api_key}"
    payload = {
        "requests": [{
            "image": {"content": image_b64},
            "features": [{"type": "TEXT_DETECTION", "maxResults": 50}]
        }]
    }

    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            annotations = data.get("responses", [{}])[0].get("textAnnotations", [])
            if annotations:
                # First element contains full detected description
                full_desc = annotations[0].get("description", "")
                return [l.strip() for l in full_desc.splitlines() if l.strip()]
    except Exception as e:
        print(f"Google Cloud Vision notice (offline or unreachable): {e}")
    return None

def call_google_gemini_multimodal(image_b64: str, api_key: str) -> Optional[Dict[str, Any]]:
    """
    Calls Google Gemini Multimodal Vision API to identify book spine/cover directly.
    """
    if "," in image_b64:
        mime_match = re.search(r"data:(image/[a-zA-Z]+);base64,", image_b64)
        mime_type = mime_match.group(1) if mime_match else "image/jpeg"
        image_b64 = image_b64.split(",", 1)[1]
    else:
        mime_type = "image/jpeg"

    models_to_try = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-flash-latest"]
    prompt = """You are an automated bookstore scanner. Look at this book cover or spine photograph.
Identify the exact:
1. "title": The main book title.
2. "author": The primary author or editor name.
3. "genre": Likely genre or category.
4. "language": Book language (default English).
5. "confidence": "high", "medium", or "low".
Return strictly valid JSON with these keys, and no extra markdown or explanations."""

    payload = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inlineData": {"mimeType": mime_type, "data": image_b64}}
            ]
        }],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}
    }

    for model in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key}
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                if text.startswith("```"):
                    text = re.sub(r"^```[a-z]*\n|\n```$", "", text, flags=re.MULTILINE).strip()
                parsed = json.loads(text)
                if isinstance(parsed, dict) and parsed.get("title"):
                    return parsed
        except Exception as e:
            print(f"Gemini single model {model} notice: {e}")
            continue

    return None

def call_google_gemini_stack(image_b64: str, api_key: str) -> Optional[List[Dict[str, Any]]]:
    """
    Calls Google Gemini Multimodal Vision API to identify multiple books stacked on top of each other
    or placed in a row on a shelf, ordered from top to bottom (or left to right).
    """
    if "," in image_b64:
        mime_match = re.search(r"data:(image/[a-zA-Z]+);base64,", image_b64)
        mime_type = mime_match.group(1) if mime_match else "image/jpeg"
        image_b64 = image_b64.split(",", 1)[1]
    else:
        mime_type = "image/jpeg"

    models_to_try = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-flash-latest"]
    prompt = """You are an automated bookstore inventory scanner.
Look very closely at this photograph of one or more books (whether stacked on top of each other, laid out side by side, in a pile, or a single book cover/spine).
Extract EVERY distinct physical book visible!
For EVERY distinct book visible, extract:
- "title": Clean, full book title as written on the spine or cover.
- "author": Author or editor name(s) if visible or known.
- "genre": Likely category (e.g. Fiction, Non-Fiction, Self-Help, Business, Philosophy, History, Science, Psychology, Religion & Spirituality).
- "language": Language (default "English").
- "confidence": "high", "medium", or "low".

Return strictly a valid JSON array of objects:
[
  {"title": "Title 1", "author": "Author 1", "genre": "Fiction", "language": "English", "confidence": "high"}
]
Return only the JSON array with no extra text or markdown formatting."""

    payload = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inlineData": {"mimeType": mime_type, "data": image_b64}}
            ]
        }],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}
    }

    for model in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key}
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                if text.startswith("```"):
                    text = re.sub(r"^```[a-z]*\n|\n```$", "", text, flags=re.MULTILINE).strip()
                parsed = json.loads(text)
                if isinstance(parsed, list) and len(parsed) > 0:
                    return parsed
                elif isinstance(parsed, dict) and "books" in parsed and isinstance(parsed["books"], list) and len(parsed["books"]) > 0:
                    return parsed["books"]
        except Exception as e:
            print(f"Gemini stack model {model} notice: {e}")
            continue

    return None

def extract_candidates_from_text(
    raw_text: str,
    image_data: Optional[str] = None,
    google_api_key: Optional[str] = None,
    engine: str = "gemini"
) -> Dict[str, Any]:
    """
    Analyzes extracted text or image using Google Gemini Multimodal Vision,
    with catalog-guided matching against store titles.
    """
    api_key = google_api_key if is_valid_google_key(google_api_key) else get_google_api_key()

    # Try Google Gemini Multimodal Vision
    if image_data and api_key:
        gemini_result = call_google_gemini_multimodal(image_data, api_key)
        if gemini_result and gemini_result.get("title"):
            g_title = gemini_result.get("title", "").strip()
            g_author = gemini_result.get("author", "").strip()
            # Cross-reference with bookstore inventory for exact catalog ID and placement
            cat_search = search_engine.search_books(g_title)
            if cat_search["exact_matches"]:
                top = cat_search["exact_matches"][0]
                return {
                    "title": top["title"],
                    "author": top["author"],
                    "genre": top["genre"],
                    "language": top.get("language", "English"),
                    "confidence": "high",
                    "flag_uncertain": False,
                    "matched_existing": True,
                    "engine": "Google Gemini Vision AI",
                    "warning": None
                }
            return {
                "title": g_title,
                "author": g_author,
                "genre": gemini_result.get("genre", ""),
                "language": gemini_result.get("language", "English"),
                "confidence": gemini_result.get("confidence", "high"),
                "flag_uncertain": gemini_result.get("confidence") == "low",
                "matched_existing": False,
                "engine": "Google Gemini Vision AI",
                "warning": None
            }

    # 2. Try Google Cloud Vision API (TEXT_DETECTION)
    if image_data and api_key:
        vision_lines = call_google_cloud_vision(image_data, api_key)
        if vision_lines:
            raw_text = "\n".join(vision_lines)

    # 3. Catalog-Guided N-Gram & Fuzzy Matching
    raw_lines = [l.strip() for l in raw_text.splitlines() if l.strip()]
    cleaned_lines = []
    for l in raw_lines:
        c = clean_ocr_line(l)
        if len(c) >= 2 and c.lower() not in COVER_NOISE_WORDS:
            cleaned_lines.append(c)

    if not cleaned_lines:
        return {
            "title": "",
            "author": "",
            "genre": "",
            "language": "English",
            "confidence": "uncertain",
            "flag_uncertain": True,
            "matched_existing": False,
            "engine": "Store Catalog Matcher",
            "warning": "No readable text detected on cover or spine. Please enter manually or retry."
        }

    best_match = None
    best_score = 0.0

    # 1. Full text check against store catalog (fast indexed SQL lookup)
    full_text = " ".join(cleaned_lines)
    full_search = search_engine.search_books(full_text, include_fuzzy=False)
    if full_search["exact_matches"]:
        top = full_search["exact_matches"][0]
        sim = max(
            search_engine.string_similarity(full_text, top["title"]),
            search_engine.token_similarity(full_text, top["title"])
        )
        if sim >= 0.75:
            best_match = top
            best_score = sim

    # 2. Individual line checks (fast indexed SQL lookup for lines >= 4 chars)
    if not best_match:
        for line in cleaned_lines:
            if len(line) < 4 or line.lower() in COVER_NOISE_WORDS:
                continue
            line_search = search_engine.search_books(line, include_fuzzy=False)
            if line_search["exact_matches"]:
                m = line_search["exact_matches"][0]
                sim = max(
                    search_engine.string_similarity(line, m["title"]),
                    search_engine.token_similarity(line, m["title"])
                )
                if sim > best_score and sim >= 0.75:
                    best_match = m
                    best_score = sim

    # 3. 2-line sliding window for split titles
    if not best_match:
        for i in range(len(cleaned_lines) - 1):
            pair_text = f"{cleaned_lines[i]} {cleaned_lines[i+1]}"
            if len(pair_text) < 5:
                continue
            pair_search = search_engine.search_books(pair_text, include_fuzzy=False)
            if pair_search["exact_matches"]:
                m = pair_search["exact_matches"][0]
                sim = max(
                    search_engine.string_similarity(pair_text, m["title"]),
                    search_engine.token_similarity(pair_text, m["title"])
                )
                if sim > best_score and sim >= 0.75:
                    best_match = m
                    best_score = sim
                    best_score = sim

    # Return verified catalog match only if good confidence
    if best_match and best_score >= 0.75:
        return {
            "title": best_match["title"],
            "author": best_match["author"],
            "genre": best_match.get("genre", ""),
            "language": best_match.get("language", "English"),
            "confidence": "high",
            "flag_uncertain": False,
            "matched_existing": True,
            "match_score": round(best_score, 2),
            "engine": "Store Catalog Matcher",
            "warning": None
        }

    # 4. Accurate Visual Text Extraction directly from book cover/spine
    detected_title, detected_author = extract_visual_cover_info(cleaned_lines)

    flag_uncertain = len(detected_title) < 3
    warning = "Please verify title and author before saving." if flag_uncertain else None
    detected_genre = predict_genre_with_llm(detected_title, detected_author) if detected_title else ""

    return {
        "title": detected_title,
        "author": detected_author,
        "genre": detected_genre,
        "language": "English",
        "confidence": "high" if (detected_title and detected_author) else ("medium" if detected_title else "low"),
        "flag_uncertain": flag_uncertain,
        "matched_existing": False,
        "engine": "Visual Cover Scanner",
        "warning": warning
    }

def extract_visual_cover_info(cleaned_lines: List[str]) -> Tuple[str, str]:
    """
    Intelligently scores and extracts Title and Author from clean OCR lines,
    filtering out taglines, subtitles, review blurbs, and publisher artifacts.
    """
    valid_lines = [l for l in cleaned_lines if not is_garbage_line(l)]
    if not valid_lines:
        return "", ""

    # Check for author explicitly prefixed (e.g. "By Scott Young")
    detected_author = ""
    for line in valid_lines:
        line_lower = line.lower()
        for prefix in AUTHOR_PREFIXES:
            if line_lower.startswith(prefix + " "):
                author_cand = line[len(prefix):].strip()
                if not is_garbage_line(author_cand):
                    detected_author = author_cand
                    break
        if detected_author:
            break

    # Score candidates for Title
    title_candidates = []
    for line in valid_lines:
        if line == detected_author:
            continue
        # Skip lines starting with "foreword by" or "introduction by"
        if any(line.lower().startswith(p) for p in ["foreword by", "introduction by", "preface by"]):
            continue

        words = line.split()
        score = 0.0

        # Book titles are concise (1-5 words)
        if 1 <= len(words) <= 4:
            score += 10.0
        elif len(words) == 5:
            score += 6.0
        elif len(words) >= 7:
            score -= 6.0

        # Character length: ideal title is 4-32 characters
        if 4 <= len(line) <= 30:
            score += 6.0
        elif len(line) > 45:
            score -= 6.0

        # Uppercase or Title Case
        if line.isupper():
            score += 5.0
        elif line.istitle():
            score += 4.0

        # Penalize sentences with periods or question marks
        if "." in line or "?" in line or "!" in line:
            score -= 8.0

        # Penalize subtitle words like "how to", "outsmart", "guide to", etc.
        if any(w in line.lower() for w in ["outsmart", "accelerate", "guide to", "how to", "secrets of", "manual for"]):
            score -= 6.0

        title_candidates.append((score, line))

    title_candidates.sort(key=lambda x: x[0], reverse=True)
    detected_title = title_candidates[0][1] if title_candidates else ""

    # If author was not found via prefix, score author candidates
    if not detected_author:
        author_candidates = []
        for line in valid_lines:
            if line == detected_title:
                continue
            if any(line.lower().startswith(p) for p in ["foreword by", "introduction by", "preface by"]):
                continue
            words = line.split()
            # Authors are usually 2-3 words (e.g. "Scott Young", "Scott H. Young")
            if len(words) in (2, 3):
                score = 5.0
                if re.match(r"^[A-Z][a-zA-Z\.\'\-]+(?:\s+[A-Z][a-zA-Z\.\'\-]+)+$", line):
                    score += 10.0
                if line.isupper():
                    score += 2.0
                author_candidates.append((score, line))
            elif len(words) == 1 and line.istitle() and len(line) > 3:
                author_candidates.append((1.0, line))

        if author_candidates:
            author_candidates.sort(key=lambda x: x[0], reverse=True)
            detected_author = author_candidates[0][1]

    # Clean up formatting
    if detected_title.isupper():
        detected_title = detected_title.title()
    if detected_author.isupper():
        detected_author = detected_author.title()

    detected_title = re.sub(r"^[^\w]+|[^\w]+$", "", detected_title).strip()
    detected_author = re.sub(r"^[^\w]+|[^\w]+$", "", detected_author).strip()

    return detected_title, detected_author

def scan_books_from_photo(
    image_data: str,
    google_api_key: Optional[str] = None
) -> List[Dict[str, Any]]:
    """
    Primary photo scanning function for the Bookstore Point-of-Sale / Sell:
    1. Sends photo of the book(s) being sold/taken to Gemini Vision AI.
    2. Extracts all visible books with title, author, genre.
    3. Cross-references each detected book with the internal library inventory:
       - If found internally: attaches book_id, current shelf location, and marks found_internally = True.
       - If not found internally: marks found_internally = False, keeps title, author, genre.
    """
    api_key = google_api_key if is_valid_google_key(google_api_key) else get_google_api_key()
    detected_list = []

    # 1. Try Gemini Vision Stack scanner
    if image_data and api_key:
        stack_res = call_google_gemini_stack(image_data, api_key)
        if stack_res and isinstance(stack_res, list):
            detected_list = stack_res

    # 2. If Gemini didn't return list, try single multimodal vision
    if not detected_list and image_data and api_key:
        single_res = call_google_gemini_multimodal(image_data, api_key)
        if single_res and single_res.get("title"):
            detected_list = [single_res]

    final_books = []
    used_book_ids = set()
    for idx, item in enumerate(detected_list):
        raw_title = (item.get("title") or "").strip()
        raw_author = (item.get("author") or "").strip()
        raw_genre = (item.get("genre") or "").strip()
        if not raw_title:
            continue

        # Look up in internal library inventory (any available rack is fine; skip already-claimed copies)
        matched = database.find_internal_book_for_sale(raw_title, raw_author, exclude_book_ids=used_book_ids)
        if matched and matched.get("book_id"):
            used_book_ids.add(matched["book_id"])

        if matched and matched.get("found_internally"):
            final_books.append({
                "scan_id": f"scan-{idx+1}",
                "title": matched.get("title") or raw_title,
                "author": matched.get("author") or raw_author or "Author",
                "genre": matched.get("genre") or raw_genre or "General Non-Fiction",
                "found_internally": True,
                "book_id": matched.get("book_id"),
                "rack": matched.get("rack"),
                "column_num": matched.get("column_num"),
                "position": matched.get("position"),
                "location_english": matched.get("location_english") or "Unassigned shelf",
                "has_location": matched.get("has_location", False),
                "image_url": matched.get("image_url") or "",
                "selling_price": 0.0
            })
        else:
            # Not found in internal library: It's okay! We still allow selling and adding price
            final_books.append({
                "scan_id": f"scan-{idx+1}",
                "title": raw_title,
                "author": raw_author or "Author",
                "genre": raw_genre or "General Non-Fiction",
                "found_internally": False,
                "book_id": None,
                "rack": None,
                "column_num": None,
                "position": None,
                "location_english": "Not in internal library (OK to sell)",
                "has_location": False,
                "image_url": "",
                "selling_price": 0.0
            })

    return final_books

def detect_multiple_books_in_image(
    raw_text_blocks: List[str],
    batch_image_hashes: Optional[List[str]] = None,
    current_image_hash: Optional[str] = None,
    image_data: Optional[str] = None,
    google_api_key: Optional[str] = None,
    engine: str = "gemini"
) -> List[Dict[str, Any]]:
    """
    Workflow B: Processes multiple books captured in one image (books stacked one on top of each other,
    or shelf row). Segments spines into individual candidate book records ordered from top to bottom.
    Uses Google Gemini Multimodal Vision AI.
    Flags duplicates and uncertain items.
    """
    api_key = google_api_key if is_valid_google_key(google_api_key) else get_google_api_key()
    candidates = []
    is_dup_image = False
    if current_image_hash and batch_image_hashes and current_image_hash in batch_image_hashes:
        is_dup_image = True

    # Try Google Gemini Vision
    if image_data and api_key:
        gemini_stack = call_google_gemini_stack(image_data, api_key)
        if gemini_stack and len(gemini_stack) > 0:
            conn = database.get_db_connection()
            cursor = conn.cursor()
            for idx, g_cand in enumerate(gemini_stack):
                g_title = (g_cand.get("title") or "").strip()
                g_author = (g_cand.get("author") or "").strip()
                g_genre = (g_cand.get("genre") or "").strip()
                if not g_title:
                    continue

                # Cross-reference with store catalog only if title matches closely
                cat_search = search_engine.search_books(g_title)
                matched_existing = False
                if cat_search.get("exact_matches"):
                    top = cat_search["exact_matches"][0]
                    # Only override title if it's virtually an exact match, but never replace a clean short title with a completely different subtitle
                    top_title = top.get("title", "")
                    if top_title.lower() == g_title.lower():
                        g_title = top_title
                        if not g_author and top.get("author"):
                            g_author = top["author"]
                        g_genre = top.get("genre", g_genre)
                        matched_existing = True
                    elif g_title.lower() in top_title.lower() and not g_author and top.get("author"):
                        g_author = top["author"]

                if not g_genre:
                    g_genre = predict_genre_with_llm(g_title, g_author)

                cursor.execute(
                    "SELECT book_id, rack, column_num, position, location_english FROM books WHERE lower(title) = ? AND status = 'Available'",
                    (g_title.lower(),)
                )
                existing_copies = cursor.fetchall()
                existing_count = len(existing_copies)
                best_copy = existing_copies[0] if existing_copies else None

                item = {
                    "candidate_index": idx + 1,
                    "position": idx + 1,
                    "title": g_title,
                    "author": g_author,
                    "genre": g_genre,
                    "language": g_cand.get("language", "English"),
                    "confidence": g_cand.get("confidence", "high"),
                    "flag_uncertain": g_cand.get("confidence") == "low",
                    "matched_existing": matched_existing or existing_count > 0,
                    "existing_in_inventory": existing_count > 0,
                    "existing_copies_count": existing_count,
                    "available_book_id": best_copy["book_id"] if best_copy else None,
                    "location_english": best_copy["location_english"] if best_copy else "",
                    "info_message": f"Title exists in store ({existing_count} copies)" if existing_count > 0 else "New title",
                    "engine": "Google Gemini Vision AI",
                    "warning": "Same image photographed twice" if is_dup_image else None,
                    "is_duplicate_image": is_dup_image
                }
                candidates.append(item)
            conn.close()
            if candidates:
                return candidates

    # 2. Fallback: Parse raw_text_blocks into individual book spine segments
    all_blocks = []
    for b in raw_text_blocks:
        if not b or not b.strip():
            continue
        if "---" in b:
            all_blocks.extend([part.strip() for part in b.split("---") if part.strip()])
        elif "\n\n" in b:
            all_blocks.extend([part.strip() for part in b.split("\n\n") if part.strip()])
        else:
            all_blocks.append(b.strip())

    # If all_blocks only has 1 block but with several lines, group into 2-line spine segments
    if len(all_blocks) == 1 and "\n" in all_blocks[0]:
        lines = [l.strip() for l in all_blocks[0].splitlines() if l.strip()]
        if len(lines) > 2:
            all_blocks = []
            chunk = []
            for l in lines:
                chunk.append(l)
                if len(chunk) >= 2:
                    all_blocks.append("\n".join(chunk))
                    chunk = []
            if chunk:
                all_blocks.append("\n".join(chunk))

    for idx, block in enumerate(all_blocks):
        cand = extract_candidates_from_text(block, google_api_key=google_api_key)
        cand["candidate_index"] = idx + 1
        cand["position"] = idx + 1
        cand["is_duplicate_image"] = is_dup_image

        if is_dup_image:
            cand["flag_uncertain"] = True
            cand["warning"] = "Same image photographed twice in this batch. Please verify if intentional."

        if cand.get("title"):
            if not cand.get("genre"):
                cand["genre"] = predict_genre_with_llm(cand["title"], cand.get("author", ""))

            conn = database.get_db_connection()
            cursor = conn.cursor()
            cursor.execute(
                "SELECT book_id, rack, column_num, position, location_english FROM books WHERE lower(title) = ? AND status = 'Available'",
                (cand["title"].lower(),)
            )
            existing_copies = cursor.fetchall()
            conn.close()

            if existing_copies:
                cand["existing_in_inventory"] = True
                cand["existing_copies_count"] = len(existing_copies)
                cand["available_book_id"] = existing_copies[0]["book_id"]
                cand["location_english"] = existing_copies[0]["location_english"]
                cand["info_message"] = f"Title already exists in inventory ({len(existing_copies)} copies)."
            else:
                cand["existing_in_inventory"] = False
                cand["available_book_id"] = None
                cand["location_english"] = ""

        candidates.append(cand)

    return candidates

def predict_genre_with_llm(title: str, author: str = "") -> str:
    """
    Uses Google Gemini LLM / Internet lookup to classify a book into our standard set of canonical genres.
    Falls back to Open Library/Google Books internet subjects and rule-based genre classifier.
    """
    clean_title = (title or "").strip()
    clean_author = (author or "").strip()
    if not clean_title:
        return "General Non-Fiction"

    import difflib
    import genre_classifier

    # 1. First Priority: Call Google Gemini LLM with structured response
    api_key = get_google_api_key()
    if is_valid_google_key(api_key):
        prompt = (
            f"You are an expert bookstore librarian. Determine the canonical bookstore genre for the book:\n"
            f"Title: \"{clean_title}\"\n"
            f"Author: \"{clean_author}\"\n\n"
            f"Choose EXACTLY ONE from this list of canonical genres:\n"
            f"{json.dumps(genre_classifier.FIXED_COMMON_GENRES)}\n\n"
            f"Output strictly valid JSON with key 'genre', for example: {{\"genre\": \"Philosophy\"}}"
        )

        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}
        }

        models_to_try = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-flash-latest"]
        for model in models_to_try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            try:
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "x-goog-api-key": api_key}
                )
                with urllib.request.urlopen(req, timeout=4) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                    parsed = json.loads(text)
                    g = parsed.get("genre", "").strip()
                    if g in genre_classifier.FIXED_COMMON_GENRES:
                        return g
                    mapped = genre_classifier.classify_common_genre(g, clean_title)
                    if mapped and mapped != "General Non-Fiction":
                        return mapped
            except Exception:
                continue

    # 2. Second Priority: Internet Lookup via Google Books API
    try:
        q_str = f"{clean_title} {clean_author}".strip()
        gb_url = f"https://www.googleapis.com/books/v1/volumes?q={urllib.parse.quote(q_str)}&maxResults=1"
        gb_req = urllib.request.Request(gb_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(gb_req, timeout=3.5) as resp:
            gb_data = json.loads(resp.read().decode("utf-8"))
            items = gb_data.get("items", [])
            if items:
                vinfo = items[0].get("volumeInfo", {})
                cats = vinfo.get("categories", [])
                desc = vinfo.get("description", "")
                cat_str = " / ".join(cats)
                if cat_str:
                    mapped = genre_classifier.classify_common_genre(cat_str, clean_title)
                    if mapped and mapped != "General Non-Fiction":
                        return mapped
    except Exception:
        pass

    # 3. Third Priority: Check existing catalog match
    try:
        matches = search_engine.search_books(clean_title)
        if matches and matches.get("exact_matches"):
            top = matches["exact_matches"][0]
            if top.get("genre"):
                mapped = genre_classifier.classify_common_genre(top["genre"], clean_title)
                if mapped:
                    return mapped
    except Exception:
        pass

    # 4. Fourth Priority: Rule-based keyword matching
    try:
        return genre_classifier.classify_common_genre("", clean_title)
    except Exception:
        return "General Non-Fiction"


def scan_rack_video_frames(
    frames: List[str],
    rack_number: str = "40000",
    google_api_key: Optional[str] = None,
    column_hint: Optional[int] = None,
    known_titles: Optional[List[str]] = None,
    audio_clip: Optional[str] = None
) -> List[Dict[str, Any]]:
    """
    Analyzes sequential video frames of a bookstore rack using Google Gemini Vision AI.
    Books in a rack are arranged in vertical columns (top to bottom = position 1, 2, 3...).
    Supports pipelined chunk-by-chunk scanning via column_hint and known_titles deduplication.
    """
    if not frames:
        return []

    import difflib
    import genre_classifier

    api_key = google_api_key if is_valid_google_key(google_api_key) else get_google_api_key()
    if not api_key:
        return []

    clean_rack = str(rack_number or "40000").strip() or "40000"
    start_col = int(column_hint) if (column_hint and int(column_hint) >= 1) else 1
    known_list = [str(t).strip() for t in (known_titles or []) if str(t).strip()]
    known_block = ""
    if known_list:
        known_block = f"\nAlready scanned books (DO NOT include these again): {json.dumps(known_list[-60:])}\n"

    has_audio = bool(audio_clip and isinstance(audio_clip, str) and audio_clip.strip())
    audio_block = ""
    if has_audio:
        audio_block = (
            "\nAUDIO CUE RULE:\n"
            "- An audio clip recorded during this video segment is attached.\n"
            "- Listen carefully for spoken column numbers (e.g., \"Column 1\", \"Column 2\", \"Column 3\", \"Column 4\") or notes.\n"
            "- Use the spoken column number as the authoritative `column_num` for the books shown when that cue is spoken.\n"
        )

    col_instruction = (
        f'- "column_num": Integer column number (left-to-right within the new columns visible here, starting at {start_col}; increment by 1 for each distinct vertical column).'
        if column_hint is not None
        else '- "column_num": Integer column number (1 for the first column of books, 2 for the next column, etc.).'
    )

    prompt = f"""You are a bookstore inventory scanner analyzing sequential frames/photos from a rack (Rack {clean_rack}).
In this bookstore rack, books are arranged neatly in vertical columns side-by-side (left to right). One vertical stack/line of books from top to bottom is a column.
A single photo may show 1, 2, or 3+ columns at once, and consecutive photos often overlap (e.g. Photo 1 shows Col 1 & 2, Photo 2 shows Col 1, 2 & 3, Photo 3 shows Col 3 & 4).

IMPORTANT SHELF BOUNDARY RULE:
- Racks/shelves are separated horizontally by a white separator or a wooden separator (shelf board/ledge).
- Focus ONLY on the primary rack shelf that holds the majority of the books in the photo.
- If there are any books visible BELOW the horizontal white or wooden separator (or on a separate shelf above a top separator), DO NOT count or include them — they belong to a different rack.
{audio_block}{known_block}
Instructions:
1. Identify the main rack shelf (holding the majority of books) and ignore any books below (or outside) the horizontal white/wooden rack separator.
2. Examine EVERY vertical column visible on the main rack shelf from left to right and top to bottom (positions). Each distinct vertical stack of books is its own column — never merge books from a neighboring column to the right into the previous column, and never skip a column unless every book in it is already in the previously scanned list.
3. If a book is ALREADY in the previously scanned books list above, skip that already-scanned copy; if there are 2 separate physical books on the shelf (even with similar or identical titles), treat them as 2 separate books.
4. Only output NEW books on the main rack shelf whose titles are clearly legible (do NOT guess or hallucinate titles from blurry/unreadable spines).
5. For each NEW book, assign:
   - "title": Exact book title clearly visible on the spine or cover.
   - "author": Author name visible on the spine/cover; if the spine author text is small/hard to read but the book title is clearly legible and you are certain of its real author, provide the real author name (use "Author" only if genuinely unknown).
   - "genre": Likely genre/category (e.g. Fiction, Self-Help, History, Business & Economics, Philosophy, Science & Technology, General Non-Fiction).
   - "language": Language of the book (default "English").
   {col_instruction}
   - "position": Integer position from the top within that column (1 = top-most book in that column, 2 = second from top, etc.).

Return STRICTLY a valid JSON array of objects with those keys, sorted by column_num ascending then position ascending. Do not include markdown fences or extra text."""

    parts: List[Dict[str, Any]] = [{"text": prompt}]
    for frame in frames[:16]:
        if not frame or not isinstance(frame, str):
            continue
        mime_type = "image/jpeg"
        b64 = frame.strip()
        if b64.startswith("data:") and "," in b64:
            header, b64 = b64.split(",", 1)
            if "image/png" in header:
                mime_type = "image/png"
            elif "image/webp" in header:
                mime_type = "image/webp"
        parts.append({"inlineData": {"mimeType": mime_type, "data": b64}})

    if has_audio:
        audio_mime = "audio/wav"
        audio_b64 = audio_clip.strip()
        if audio_b64.startswith("data:") and "," in audio_b64:
            header, audio_b64 = audio_b64.split(",", 1)
            if ";" in header:
                audio_mime = header.split(":", 1)[1].split(";", 1)[0] or "audio/wav"
        if audio_b64:
            parts.append({"inlineData": {"mimeType": audio_mime, "data": audio_b64}})

    if len(parts) <= 1:
        return []

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}
    }

    models_to_try = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-flash-latest"]
    raw_items = None
    for model in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key}
            )
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                if text.startswith("```"):
                    text = re.sub(r"^```[a-z]*\n|\n```$", "", text, flags=re.MULTILINE).strip()
                parsed = json.loads(text)
                if isinstance(parsed, dict) and isinstance(parsed.get("books"), list):
                    parsed = parsed["books"]
                if isinstance(parsed, list):
                    raw_items = parsed
                    break
        except Exception as e:
            print(f"Gemini rack video model {model} notice: {e}")
            continue

    if not raw_items:
        return []

    def _norm_t(s: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", (s or "").lower())).strip()

    def _is_dup_title(candidate: str, prev_norms: List[str]) -> bool:
        nc = _norm_t(candidate)
        if not nc:
            return True
        c_words = set(nc.split())
        for prev in prev_norms:
            if nc == prev:
                return True
            p_words = set(prev.split())
            if c_words and p_words:
                overlap = len(c_words & p_words) / max(len(c_words), len(p_words))
                if overlap >= 0.88:
                    return True
            if difflib.SequenceMatcher(None, nc, prev).ratio() >= 0.90:
                return True
        return False

    results = []
    # Only deduplicate against titles from PREVIOUS frames/photos so 2 distinct books
    # (even identical copies or similar titles) in the same scan stay separate.
    prev_norms: List[str] = [_norm_t(t) for t in known_list if _norm_t(t)]
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        title = (item.get("title") or "").strip()
        if not title or _is_dup_title(title, prev_norms):
            continue
        author = (item.get("author") or "Author").strip() or "Author"
        raw_genre = (item.get("genre") or "").strip()
        genre = genre_classifier.classify_common_genre(raw_genre, title)
        language = (item.get("language") or "English").strip() or "English"

        try:
            col = int(item.get("column_num") or start_col)
            if col < 1:
                col = start_col
        except (ValueError, TypeError):
            col = start_col
        try:
            pos = int(item.get("position") or 1)
            if pos < 1:
                pos = 1
        except (ValueError, TypeError):
            pos = 1

        results.append({
            "title": title,
            "author": author,
            "genre": genre,
            "language": language,
            "rack": clean_rack,
            "column_num": col,
            "position": pos,
            "notes": f"Scanned from Rack {clean_rack} video"
        })

    results.sort(key=lambda x: (x["column_num"], x["position"]))
    return results

