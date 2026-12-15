import re
import logging
from typing import Optional, Dict, Any

import httpx
from django.core.cache import cache

from books.models import OfficialBook

# 設定 logger
logger = logging.getLogger(__name__)

# Google Books API 基本設定
GOOGLE_BOOKS_API_URL = "https://www.googleapis.com/books/v1/volumes"
ISBN_CACHE_PREFIX = "isbn"
CACHE_TIMEOUT = 24 * 60 * 60  # 24 hours in seconds
# 查詢失敗（逾時、限流、網路錯誤）只短暫快取，避免每次發布都同步等 Google
ERROR_CACHE_TIMEOUT = 5 * 60
# cache.get 拿到 None 分不出「沒快取」和「快取了查無資料」，查無資料改存這個值
NOT_FOUND_SENTINEL = "__isbn_not_found__"


def get_isbn_cache_key(isbn: str) -> str:
    """
    產生 ISBN 查詢的快取鍵值
    格式: isbn:{normalized_isbn}
    """
    return f"{ISBN_CACHE_PREFIX}:{isbn}"


def normalize_isbn(isbn: str) -> Optional[str]:
    """
    正規化 ISBN 格式，支援 ISBN-10 和 ISBN-13
    移除所有非數字和 X 的字元，並驗證基本格式

    Args:
        isbn: 原始 ISBN 字串

    Returns:
        正規化後的 ISBN，若格式無效則返回 None
    """
    # 移除所有空白和連字符
    cleaned = re.sub(r"[^\dX]", "", isbn.upper())

    # 驗證長度
    if len(cleaned) == 10:
        # ISBN-10: 檢查最後一位是否為數字或 X
        if not re.match(r"^\d{9}[\dX]$", cleaned):
            return None
        return cleaned
    elif len(cleaned) == 13:
        # ISBN-13: 檢查是否全為數字
        if not cleaned.isdigit():
            return None
        return cleaned
    else:
        return None


def _isbn10_check_digit(first9: str) -> str:
    total = sum((10 - i) * int(d) for i, d in enumerate(first9))
    check = (11 - total % 11) % 11
    return "X" if check == 10 else str(check)


def _isbn13_check_digit(first12: str) -> str:
    total = sum((3 if i % 2 else 1) * int(d) for i, d in enumerate(first12))
    return str((10 - total % 10) % 10)


def canonical_isbn(isbn: str) -> Optional[str]:
    """
    共用書目用的 ISBN 正規形式：去掉連字號與空白、驗檢查碼、一律轉成 13 碼。

    同一本書的 10 碼與 13 碼、有沒有連字號，都會得到同一個值，
    避免共用書目分裂成好幾筆。格式或檢查碼不對時回傳 None。
    """
    cleaned = normalize_isbn(isbn or "")
    if cleaned is None:
        return None
    if len(cleaned) == 10:
        if _isbn10_check_digit(cleaned[:9]) != cleaned[9]:
            return None
        first12 = "978" + cleaned[:9]
        return first12 + _isbn13_check_digit(first12)
    if not cleaned.startswith(("978", "979")):
        return None
    if _isbn13_check_digit(cleaned[:12]) != cleaned[12]:
        return None
    return cleaned


def isbn_lookup_variants(isbn13: str) -> list[str]:
    """
    查既有書目時要比對的寫法：13 碼本身，以及（978 開頭時）對應的 10 碼。

    修正前建立的書目可能存成 10 碼，用這個清單查才不會再多開一筆。
    """
    variants = [isbn13]
    if isbn13.startswith("978"):
        first9 = isbn13[3:12]
        variants.append(first9 + _isbn10_check_digit(first9))
    return variants


def _identifiers_match(isbn: str, identifiers) -> bool:
    """Google 回傳的 industryIdentifiers 裡有沒有這本書的 ISBN（10、13 碼都算）。"""
    target = canonical_isbn(isbn)
    if target is None:
        return False
    for item in identifiers or []:
        value = item.get("identifier") if isinstance(item, dict) else None
        if value and canonical_isbn(value) == target:
            return True
    return False


def verified_catalog_data(isbn: str) -> Optional[Dict[str, str]]:
    """
    從外部書目（Google Books，有快取）查到的書名、作者、出版社。

    只有在下面三個條件都成立時才回傳，其他情況都回傳 None
    （本地資料庫的結果不算，本地資料可能正是要被查證的那一筆）：
    - 外部回傳的書確實是這個 ISBN（Google 用 isbn: 查詢也可能回別本書）
    - 書名、作者、出版社三欄都有值（缺欄位時會留下使用者自填的內容，
      不能把那筆標成已查證）
    - 不是查詢失敗或查無資料
    """
    result = lookup_by_isbn(isbn, include_database=False)
    if not result or result.get("error") or result.get("source") == "database":
        return None
    if not result.get("isbn_matched"):
        return None
    data = {
        "title": (result.get("title") or "").strip()[:200],
        "author": (result.get("author") or "").strip()[:200],
        "publisher": (result.get("publisher") or "").strip()[:100],
    }
    if not all(data.values()):
        return None
    return data


def _get_first_official_book(candidates: list[str]) -> OfficialBook:
    """依序找第一筆存在的書目（10 碼與 13 碼寫法都試），都沒有就拋 DoesNotExist。"""
    for candidate in candidates:
        try:
            return OfficialBook.objects.get(isbn=candidate)
        except OfficialBook.DoesNotExist:
            continue
    raise OfficialBook.DoesNotExist


def _lookup_in_database(isbn: str) -> Optional[Dict[str, Any]]:
    """本地 OfficialBook 有這筆就回傳其書目資料，沒有回傳 None。"""
    candidates = [isbn]
    canonical = canonical_isbn(isbn)
    if canonical:
        candidates += [c for c in isbn_lookup_variants(canonical) if c != isbn]
    try:
        official_book = _get_first_official_book(candidates)
        logger.info(
            "Book found in database",
            extra={"isbn": isbn, "title": official_book.title},
        )
        result = {
            "title": official_book.title,
            "author": official_book.author,
            "publisher": official_book.publisher,
            "cover_url": official_book.cover_image.url
            if official_book.cover_image
            else "",
            "isbn": isbn,
            "source": "database",  # 標記資料來源
        }
        return result
    except OfficialBook.DoesNotExist:
        logger.info(
            "ISBN not found in database, checking cache",
            extra={"isbn": isbn},
        )
    except Exception:
        logger.exception(
            "Error querying database for ISBN",
            extra={"isbn": isbn},
        )
    return None


def _cache_error(cache_key: str, error: str) -> Dict[str, str]:
    """查詢失敗也短暫快取，避免外部服務出問題時每次發布都同步等逾時。"""
    result = {"error": error}
    cache.set(cache_key, result, ERROR_CACHE_TIMEOUT)
    return result


def lookup_by_isbn(
    isbn: str, include_database: bool = True
) -> Optional[Dict[str, Any]]:
    """
    透過 ISBN 查詢書籍資訊（優先查詢本地資料庫，再查快取，最後查 Google Books API）

    Args:
        isbn: ISBN-10 或 ISBN-13 字串

    Returns:
        包含書籍資訊的字典，若查詢失敗或無結果則返回 None
        格式: {
            'title': str,
            'author': str,
            'publisher': str,
            'cover_url': str,
            'isbn': str
        }
    """
    # 正規化 ISBN
    normalized_isbn = normalize_isbn(isbn)
    if not normalized_isbn:
        logger.warning("Invalid ISBN format", extra={"isbn": isbn})
        return None

    # 1. 優先查詢本地資料庫 (OfficialBook)；查證書目時略過（本地資料正是要查證的對象）
    if include_database:
        db_result = _lookup_in_database(normalized_isbn)
        if db_result is not None:
            return db_result

    # 2. 檢查快取（避免重複 API 呼叫）
    cache_key = get_isbn_cache_key(normalized_isbn)
    cached_result = cache.get(cache_key)
    if cached_result == NOT_FOUND_SENTINEL:
        logger.info("Book not found (cached)", extra={"isbn": normalized_isbn})
        return None
    if cached_result is not None:
        logger.info("Book found in cache", extra={"isbn": normalized_isbn})
        return cached_result

    logger.info("Querying Google Books API", extra={"isbn": normalized_isbn})
    # 準備 API 請求
    params = {
        "q": f"isbn:{normalized_isbn}",
    }

    try:
        # 發送請求到 Google Books API
        response = httpx.get(GOOGLE_BOOKS_API_URL, params=params, timeout=10)
        response.raise_for_status()

        # 解析回應
        data = response.json()

        # 檢查是否有結果
        if not data.get("items"):
            logger.info(
                "No book found from Google Books API",
                extra={"isbn": normalized_isbn},
            )
            cache.set(cache_key, NOT_FOUND_SENTINEL, CACHE_TIMEOUT)
            return None

        # 提取第一筆結果的書籍資訊
        book_info = data["items"][0]["volumeInfo"]

        # 準備回傳資料
        result = {
            "title": book_info.get("title", ""),
            "author": ", ".join(book_info.get("authors", [])),
            "publisher": book_info.get("publisher", ""),
            "cover_url": book_info.get("imageLinks", {}).get("thumbnail", ""),
            "isbn": normalized_isbn,
            "source": "google_api",  # 標記資料來源
            # 回傳的書是不是真的這個 ISBN；查證書目時只採用相符的結果
            "isbn_matched": _identifiers_match(
                normalized_isbn, book_info.get("industryIdentifiers")
            ),
        }

        # 快取結果
        cache.set(cache_key, result, CACHE_TIMEOUT)
        return result

    except httpx.TimeoutException:
        logger.warning(
            "Google Books API timeout",
            extra={"isbn": normalized_isbn},
        )
        return _cache_error(cache_key, "timeout")
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 429:
            logger.warning(
                "Rate limited by Google Books API",
                extra={"isbn": normalized_isbn},
            )
            return _cache_error(cache_key, "rate_limit")
        logger.error(
            "HTTP error from Google Books API",
            extra={"isbn": normalized_isbn, "status_code": e.response.status_code},
        )
        return _cache_error(cache_key, "http_error")
    except httpx.RequestError:
        logger.warning(
            "Network error querying Google Books API",
            extra={"isbn": normalized_isbn},
        )
        return _cache_error(cache_key, "network_error")
    except Exception:
        logger.exception(
            "Unexpected error querying Google Books API",
            extra={"isbn": normalized_isbn},
        )
        return _cache_error(cache_key, "unknown")
