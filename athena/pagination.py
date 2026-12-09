"""Pagination helpers (cursor-mode Firestore pagination and legacy page slicing)."""

import base64
import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

PAGE_SIZE = 15
# Cap URL cursor history for « Précédent »; overflow drops oldest and resets to page 1.
MAX_TRAIL = 20
JUMP_PAGES = 10
# Hard ceiling on client-supplied page: Firestore offset() bills every skipped doc.
MAX_PAGE = 2000

_DT_KEY = "__dt__"


def paginate(items: list, page: int, page_size: int = PAGE_SIZE) -> tuple[list, dict]:
    """Slice a materialized list for *page*; returns (page_items, pagination_dict)."""
    total = len(items)
    page = min(max(1, page), total_pages_of(total, page_size) or 1)
    offset = (page - 1) * page_size
    page_items = items[offset:offset + page_size]
    return page_items, {
        "mode": "page",
        "page": page,
        "has_prev": page > 1,
        "has_next": total > offset + page_size,
        "page_exact": True,
        **_nav(page, total, page_size),
    }


def total_pages_of(total: Optional[int], page_size: int = PAGE_SIZE) -> Optional[int]:
    """Ceiling division, or None when *total* is unknown (failed count never reads as 0)."""
    if total is None:
        return None
    return max(1, -(-total // page_size))


def resolve_page(
    page_arg: Optional[int],
    total_pages: Optional[int],
    *,
    has_cursor: bool,
    page_size: int = PAGE_SIZE,
) -> tuple[int, int]:
    """Return ``(page, offset)``, refusing offset reads when *total_pages* is None."""
    wanted = page_arg if isinstance(page_arg, int) and page_arg > 0 else 1
    if has_cursor:
        # Label only (unclamped to stale-low total); cursor drives the rows.
        return min(wanted, MAX_PAGE), 0
    if total_pages is None:
        if wanted > 1:
            logger.warning(
                "resolve_page: offset read refused — total unknown (page=%d)", wanted
            )
        return 1, 0
    page = min(wanted, total_pages, MAX_PAGE)
    return page, (page - 1) * page_size


def _nav(page: int, total: Optional[int], page_size: int = PAGE_SIZE) -> dict:
    """Shared jump-target and capability flags for page and cursor pagination."""
    last_page = total_pages_of(total, page_size)
    has_total = last_page is not None
    # Jump targets must land strictly between « Début » and « Fin »; requires
    # has_total and page <= last_page so cursor pages past a stale total don't jump wrong.
    in_range = has_total and page <= last_page
    jump_prev = page - JUMP_PAGES if in_range and page - JUMP_PAGES > 1 else None
    jump_next = (
        page + JUMP_PAGES if in_range and page + JUMP_PAGES < last_page else None
    )
    show_first = page > 2
    return {
        "total": total,
        "total_pages": last_page,
        "last_page": last_page,
        "has_total": has_total,
        "prev_page": max(1, page - 1),
        "next_page": page + 1,
        "jump_prev_page": jump_prev,
        "jump_next_page": jump_next,
        "show_first": show_first,
        "show_end": has_total and last_page > page + 1,
        "show_jump": jump_prev is not None or jump_next is not None,
        "jump_size": JUMP_PAGES,
        # Keep « Début » enabled whenever total is unknown or active on jumped pages.
        "first_possible": (not has_total) or last_page >= 3 or show_first,
        "last_possible": has_total and last_page >= 3,
        "jump_possible": has_total and last_page >= JUMP_PAGES + 2,
    }


def encode_cursor(values: list[Any]) -> str:
    """Encode order-key values (preserving aware datetimes) into a URL-safe token."""
    def _enc(v: Any) -> Any:
        if isinstance(v, datetime):
            return {_DT_KEY: v.isoformat()}
        return v

    raw = json.dumps([_enc(v) for v in values], ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def decode_cursor(token: Optional[str]) -> Optional[list[Any]]:
    """Decode a cursor token, returning None on empty/malformed input (page 1 fallback)."""
    if not token:
        return None
    try:
        padded = token + "=" * (-len(token) % 4)
        values = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        out: list[Any] = []
        for v in values:
            if isinstance(v, dict) and _DT_KEY in v:
                dt = datetime.fromisoformat(v[_DT_KEY])
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                out.append(dt)
            else:
                out.append(v)
        return out
    except Exception:
        # Malformed/foreign token: degrade to the first page rather than 500.
        logger.warning("decode_cursor: malformed cursor token ignored")
        return None


def keyset_page(
    rows: list[Any],
    key_of,
    cursor_values: Optional[list[Any]],
    limit: int,
    *,
    descending: bool = True,
) -> tuple[list[Any], Optional[list[Any]], bool]:
    """Page a materialized list by total immutable order key (ending with id).

    Returns ``(page, next_cursor_values, has_more)``; ``next_cursor_values``
    is minted from the last returned row (None on the last page).
    """
    if limit <= 0:
        return [], None, bool(rows)

    ordered = sorted(rows, key=key_of, reverse=descending)
    if cursor_values is not None:
        marker = tuple(cursor_values)

        def _after(row: Any) -> bool:
            key = tuple(_as_key_tuple(key_of(row)))
            try:
                return key < marker if descending else key > marker
            except TypeError:
                # Foreign cursor (wrong arity/types): degrade to page 1.
                return True

        ordered = [r for r in ordered if _after(r)]

    page = ordered[:limit]
    has_more = len(ordered) > limit
    next_values = _as_key_tuple(key_of(page[-1])) if (has_more and page) else None
    return page, (list(next_values) if next_values is not None else None), has_more


def _as_key_tuple(key: Any) -> tuple:
    """Normalize a sort key to a tuple so scalars and tuples compare alike."""
    return tuple(key) if isinstance(key, (tuple, list)) else (key,)


def parse_trail(raw: Optional[str]) -> list[str]:
    """Parse the comma-separated cursor trail from the query string."""
    if not raw:
        return []
    return [t for t in raw.split(",") if t][-MAX_TRAIL:]


def cursor_pagination(
    *,
    cursor: Optional[str],
    trail: list[str],
    next_cursor: Optional[str],
    url: str,
    target: str,
    extra_vals: Optional[dict] = None,
    page: Optional[int] = None,
    total: Optional[int] = None,
    page_size: int = PAGE_SIZE,
) -> dict:
    """Build pagination context for components/pagination.html (cursor mode)."""
    resolved = (
        min(page, MAX_PAGE)
        if isinstance(page, int) and page > 0
        else len(trail) + (2 if cursor else 1)
    )
    # Jumped-to pages lack a trail/cursor yet still need « Précédent » via offset.
    has_prev = bool(cursor) or resolved > 1
    prev_cursor = trail[-1] if trail else ""
    prev_trail = ",".join(trail[:-1])
    next_trail = ",".join(([*trail, cursor] if cursor else trail)[-MAX_TRAIL:])
    return {
        "mode": "cursor",
        "page": resolved,
        "page_exact": isinstance(page, int) and page > 0,
        "has_prev": has_prev,
        # Driven by limit+1 fetch, never by total, so stale counts cannot strand the reader.
        "has_next": bool(next_cursor),
        "next_cursor": next_cursor or "",
        "next_trail": next_trail,
        "prev_cursor": prev_cursor,
        "prev_trail": prev_trail,
        "url": url,
        "target": target,
        "extra_vals": extra_vals,
        **_nav(resolved, total, page_size),
    }
