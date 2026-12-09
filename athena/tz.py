"""Timezone helpers for Pallas Athena (stored UTC, displayed America/Toronto)."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

EASTERN_TZID = "America/Toronto"
MTL = ZoneInfo(EASTERN_TZID)
TORONTO = MTL


def to_mtl(dt: datetime | None) -> datetime | None:
    """Convert UTC (or naive) datetime to Montréal time; pass None/dates through."""
    if dt is None:
        return None
    if not isinstance(dt, datetime):
        return dt  # date-only objects — nothing to shift
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MTL)


to_toronto = to_mtl


def mtl_to_utc(dt: datetime | None) -> datetime | None:
    """Interpret naive HTML form datetime as Montréal local time and return UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MTL)
    return dt.astimezone(timezone.utc)


__all__ = [
    "EASTERN_TZID",
    "MTL",
    "TORONTO",
    "to_mtl",
    "to_toronto",
    "mtl_to_utc",
]
