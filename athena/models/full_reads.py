"""Whole-collection reads inside a transaction, capped.

Used by financial statements to read ledgers, invoices, time entries, and
disbursements in one consistent read-only transaction. Strict fail-closed:
read errors and cap truncation (``TruncatedRead``) propagate rather than
returning partial totals, and no ``select()`` projection is used so missing
fields are never silently read as zero. Row ``id`` always comes from ``snap.id``.
"""

from __future__ import annotations

from typing import Optional

#: The most rows one whole-collection read may return before it RAISES.
FULL_READ_CAP = 100_000


class TruncatedRead(RuntimeError):
    """A whole-collection read reached its cap: the rows it returned are
    not the collection, and nothing may be computed from them."""


def _fields(snap) -> dict:
    """*snap*'s decoded fields, without ``to_dict()``'s second deep copy
    (the private-API reliance the module docstring describes). A snapshot
    that does not exist has no fields, as ``to_dict()``'s None had."""
    if not snap.exists:
        return {}
    data = getattr(snap, "_data", None)
    if isinstance(data, dict):
        return data
    return snap.to_dict() or {}


def stream_all(query, *, transaction, cap: Optional[int] = None) -> list[dict]:
    """Every document of *query* (a collection reference or a query), read
    inside *transaction*, as ``{**fields, "id": snap.id}`` — or
    :class:`TruncatedRead` when more than *cap* (default ``FULL_READ_CAP``,
    read at call time) exist. The stream is consumed here, inside the
    caller's transaction body (a stream consumed after the body returns has
    no transaction left)."""
    if cap is None:
        cap = FULL_READ_CAP
    rows = []
    for snap in query.limit(cap + 1).stream(transaction=transaction):
        rows.append({**_fields(snap), "id": snap.id})
    if len(rows) > cap:
        raise TruncatedRead(f"whole-collection read truncated at {cap} rows")
    return rows
