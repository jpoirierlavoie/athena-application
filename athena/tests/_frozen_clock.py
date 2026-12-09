"""Freeze utils.deadlines clock for tests while preserving isinstance(..., datetime)
for Firestore DatetimeWithNanoseconds values."""

from datetime import datetime

_REAL_DATETIME = datetime


class _FrozenMeta(type):
    """Keep isinstance(x, frozen) equal to isinstance(x, datetime)."""

    def __instancecheck__(cls, instance) -> bool:
        return isinstance(instance, _REAL_DATETIME)

    def __subclasscheck__(cls, subclass) -> bool:
        return issubclass(subclass, _REAL_DATETIME)


def frozen_datetime(instant: datetime) -> type:
    if instant.tzinfo is None:
        raise ValueError("the frozen instant must be tz-aware")

    class _Clock(datetime, metaclass=_FrozenMeta):
        @classmethod
        def now(cls, tz=None):
            return instant if tz is None else instant.astimezone(tz)

    return _Clock


def freeze_deadlines(monkeypatch, instant: datetime) -> None:
    from utils import deadlines

    monkeypatch.setattr(deadlines, "datetime", frozen_datetime(instant))
