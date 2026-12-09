"""Unit tests for utils/deadlines.py — Quebec judicial deadline computation."""

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from datetime import date, datetime, timedelta, timezone

import pytest

from utils.deadlines import (
    CIVIL,
    PROCEDURAL,
    add_jours_ouvrables,
    compute_deadline,
    days_until,
    effective_due,
    is_art_82_day,
    is_juridical_day,
    is_past_due,
    last_action_day,
    next_juridical_day,
    prev_juridical_day,
    get_quebec_holidays,
    today_mtl,
    today_utc,
    _easter_sunday,
)


# ── Easter calculation ────────────────────────────────────────────────────


def test_easter_2024():
    assert _easter_sunday(2024) == date(2024, 3, 31)


def test_easter_2025():
    assert _easter_sunday(2025) == date(2025, 4, 20)
    holidays = get_quebec_holidays(2025)
    assert date(2025, 4, 18) in holidays
    assert date(2025, 4, 21) in holidays


def test_easter_2026():
    assert _easter_sunday(2026) == date(2026, 4, 5)


# ── Holiday computation ───────────────────────────────────────────────────


def test_patriots_day_2025():
    holidays = get_quebec_holidays(2025)
    assert date(2025, 5, 19) in holidays
    assert date(2025, 5, 25) not in holidays


def test_labour_day_2025():
    holidays = get_quebec_holidays(2025)
    assert date(2025, 9, 1) in holidays


def test_thanksgiving_2025():
    holidays = get_quebec_holidays(2025)
    assert date(2025, 10, 13) in holidays


def test_christmas_on_sunday():
    """Dec 26 is a procedural holiday every year (art. 82 C.p.c.), not an observed Christmas; civil calendar treats it as a jour ouvrable (art. 61(23) h) L.i.)."""
    assert date(2022, 12, 25).weekday() == 6
    assert date(2022, 12, 25) in get_quebec_holidays(2022)
    assert date(2022, 12, 26) in get_quebec_holidays(2022, regime=PROCEDURAL)
    assert date(2022, 12, 26) not in get_quebec_holidays(2022, regime=CIVIL)
    assert is_juridical_day(date(2022, 12, 26), regime=CIVIL) is True


def test_new_years_on_sunday():
    """Jan 2 is a procedural holiday every year (art. 82 C.p.c.); civil calendar has no substitute for Jan 1 (art. 61(23) b) L.i.)."""
    assert date(2023, 1, 1).weekday() == 6
    assert date(2023, 1, 1) in get_quebec_holidays(2023)
    assert date(2023, 1, 2) in get_quebec_holidays(2023, regime=PROCEDURAL)
    assert date(2023, 1, 2) not in get_quebec_holidays(2023, regime=CIVIL)
    assert is_juridical_day(date(2023, 1, 2), regime=CIVIL) is True


def test_fete_nationale_on_sunday_has_no_substitute():
    """June 24 has no Sunday substitute (art. 61(23) e) L.i.), so June 25 is juridical on both calendars."""
    assert date(2018, 6, 24).weekday() == 6
    for regime in (PROCEDURAL, CIVIL):
        holidays = get_quebec_holidays(2018, regime=regime)
        assert date(2018, 6, 24) in holidays
        assert date(2018, 6, 25) not in holidays
        assert is_juridical_day(date(2018, 6, 25), regime=regime) is True


def test_canada_day_on_sunday():
    """July 1 falling on Sunday shifts to Monday July 2 on both calendars (art. 61(23) f) L.i.)."""
    assert date(2018, 7, 1).weekday() == 6
    for regime in (PROCEDURAL, CIVIL):
        holidays = get_quebec_holidays(2018, regime=regime)
        assert date(2018, 7, 1) in holidays
        assert date(2018, 7, 2) in holidays
        assert is_juridical_day(date(2018, 7, 2), regime=regime) is False


def test_all_holidays_2025_count():
    """Civil calendar has 9 dated holidays (art. 61(23) L.i.); procedural adds Jan 2 and Dec 26 (art. 82 C.p.c.)."""
    assert len(get_quebec_holidays(2025, regime=CIVIL)) == 9
    procedural = get_quebec_holidays(2025, regime=PROCEDURAL)
    assert len(procedural) == 11
    assert set(procedural) - set(get_quebec_holidays(2025, regime=CIVIL)) == {
        date(2025, 1, 2), date(2025, 12, 26),
    }
    assert get_quebec_holidays(2025) == procedural


# ── is_juridical_day ─────────────────────────────────────────────────────


def test_is_juridical_day_weekday():
    assert is_juridical_day(date(2025, 3, 3)) is True


def test_is_juridical_day_saturday():
    assert is_juridical_day(date(2025, 3, 1)) is False


def test_is_juridical_day_sunday():
    assert is_juridical_day(date(2025, 3, 2)) is False


def test_is_juridical_day_holiday():
    assert is_juridical_day(date(2025, 1, 1)) is False


def test_is_juridical_day_good_friday():
    assert is_juridical_day(date(2025, 4, 18)) is False


def test_is_juridical_day_easter_monday():
    assert is_juridical_day(date(2025, 4, 21)) is False


# ── next_juridical_day / prev_juridical_day ───────────────────────────────


def test_next_juridical_day_already_juridical():
    assert next_juridical_day(date(2025, 3, 3)) == date(2025, 3, 3)


def test_next_juridical_day_from_saturday():
    assert next_juridical_day(date(2025, 3, 1)) == date(2025, 3, 3)


def test_next_juridical_day_from_sunday():
    assert next_juridical_day(date(2025, 3, 2)) == date(2025, 3, 3)


def test_prev_juridical_day_already_juridical():
    assert prev_juridical_day(date(2025, 3, 3)) == date(2025, 3, 3)


def test_prev_juridical_day_from_saturday():
    assert prev_juridical_day(date(2025, 3, 8)) == date(2025, 3, 7)


def test_prev_juridical_day_from_sunday():
    assert prev_juridical_day(date(2025, 3, 9)) == date(2025, 3, 7)


# ── compute_deadline — forward ────────────────────────────────────────────


def test_basic_forward_deadline():
    result = compute_deadline(date(2025, 3, 3), 10, "after")
    assert result == date(2025, 3, 13)
    assert is_juridical_day(result)


def test_forward_lands_on_saturday():
    result = compute_deadline(date(2025, 3, 3), 5, "after")
    assert result == date(2025, 3, 10)


def test_forward_lands_on_sunday():
    result = compute_deadline(date(2025, 3, 3), 6, "after")
    assert result == date(2025, 3, 10)


def test_forward_lands_on_holiday():
    result = compute_deadline(date(2025, 6, 10), 14, "after")
    assert result == date(2025, 6, 25)


def test_forward_lands_on_holiday_before_weekend():
    result = compute_deadline(date(2025, 4, 3), 15, "after")
    assert result == date(2025, 4, 22)


def test_zero_delay_on_holiday():
    """0-day procedural delay on Jan 1 skips Jan 2 (art. 82 C.p.c.) to next juridical day."""
    result = compute_deadline(date(2025, 1, 1), 0, "after")
    assert result == date(2025, 1, 3)


def test_zero_delay_on_weekday():
    result = compute_deadline(date(2025, 3, 3), 0, "after")
    assert result == date(2025, 3, 3)


# ── compute_deadline — backward ───────────────────────────────────────────


def test_backward_lands_on_saturday():
    result = compute_deadline(date(2025, 3, 17), 9, "before")
    assert result == date(2025, 3, 7)


def test_backward_lands_on_sunday():
    result = compute_deadline(date(2025, 3, 17), 8, "before")
    assert result == date(2025, 3, 7)


def test_backward_lands_on_holiday():
    result = compute_deadline(date(2025, 4, 22), 1, "before")
    assert result == date(2025, 4, 17)


def test_zero_delay_backward():
    result = compute_deadline(date(2025, 3, 3), 0, "before")
    assert result == date(2025, 3, 3)


# ── Holiday cluster ───────────────────────────────────────────────────────


def test_holiday_cluster():
    assert not is_juridical_day(date(2025, 4, 18))
    assert not is_juridical_day(date(2025, 4, 19))
    assert not is_juridical_day(date(2025, 4, 20))
    assert not is_juridical_day(date(2025, 4, 21))

    assert is_juridical_day(date(2025, 4, 22))

    assert compute_deadline(date(2025, 4, 14), 4, "after") == date(2025, 4, 22)
    assert compute_deadline(date(2025, 4, 17), 4, "after") == date(2025, 4, 22)


# ── add_jours_ouvrables (business days — avis de la Loi sur la presse) ────


def test_add_jours_ouvrables_plain_week():
    assert add_jours_ouvrables(date(2026, 7, 13), 2) == date(2026, 7, 15)


def test_add_jours_ouvrables_skips_weekend():
    assert add_jours_ouvrables(date(2026, 7, 16), 3) == date(2026, 7, 21)


def test_add_jours_ouvrables_golden_thursday_with_holiday_monday():
    """Statutory-holiday Monday inside the business-day window is skipped."""
    assert not is_juridical_day(date(2026, 5, 18))
    assert add_jours_ouvrables(date(2026, 5, 14), 3) == date(2026, 5, 20)


def test_add_jours_ouvrables_zero_is_identity():
    assert add_jours_ouvrables(date(2026, 7, 13), 0) == date(2026, 7, 13)
    assert add_jours_ouvrables(date(2026, 7, 18), 0) == date(2026, 7, 18)


# ── Lateness: today_mtl / is_past_due / days_until ───────────────────────


def test_is_past_due_yesterday_today_tomorrow():
    today = date(2026, 7, 31)
    assert is_past_due(date(2026, 7, 30), today=today) is True
    assert is_past_due(date(2026, 7, 31), today=today) is False
    assert is_past_due(date(2026, 8, 1), today=today) is False


def test_is_past_due_undated_is_never_late():
    assert is_past_due(None, today=date(2026, 7, 31)) is False
    assert days_until(None, today=date(2026, 7, 31)) is None


def test_is_past_due_accepts_a_midnight_utc_datetime():
    """Date-only fields sit at midnight UTC; their UTC date is used directly without Montréal shift."""
    stored = datetime(2026, 7, 30, 0, 0, tzinfo=timezone.utc)
    assert is_past_due(stored, today=date(2026, 7, 31)) is True
    assert is_past_due(stored, today=date(2026, 7, 30)) is False
    assert is_past_due(datetime(2026, 7, 30, 0, 0), today=date(2026, 7, 31)) is True


def test_lateness_prorogues_to_the_next_juridical_day():
    """Non-juridical deadlines prorogue to the next juridical day before lateness is evaluated."""
    saturday = date(2026, 7, 18)
    assert not is_juridical_day(saturday)
    assert effective_due(saturday) == date(2026, 7, 20)
    assert is_past_due(saturday, today=date(2026, 7, 17)) is False
    assert is_past_due(saturday, today=date(2026, 7, 19)) is False
    assert is_past_due(saturday, today=date(2026, 7, 20)) is False
    assert is_past_due(saturday, today=date(2026, 7, 21)) is True
    holiday = date(2026, 7, 1)
    assert not is_juridical_day(holiday)
    assert effective_due(holiday) == date(2026, 7, 2)
    assert is_past_due(holiday, today=date(2026, 7, 2)) is False
    assert is_past_due(holiday, today=date(2026, 7, 3)) is True
    friday = date(2026, 7, 17)
    assert effective_due(friday) == friday
    assert is_past_due(friday, today=date(2026, 7, 18)) is True


def test_days_until_and_is_past_due_can_never_disagree():
    """Countdown reaches 0 on last actionable day and goes negative only when truly late."""
    saturday = date(2026, 7, 18)
    for today, expected_days, expected_late in (
        (date(2026, 7, 17), 3, False),
        (date(2026, 7, 19), 1, False),
        (date(2026, 7, 20), 0, False),
        (date(2026, 7, 21), -1, True),
    ):
        assert days_until(saturday, today=today) == expected_days, today
        assert is_past_due(saturday, today=today) is expected_late, today
        assert (days_until(saturday, today=today) < 0) == is_past_due(
            saturday, today=today
        )


def test_days_until_is_signed():
    """Signed countdown preserves distinction between due today and overdue."""
    today = date(2026, 7, 31)
    assert days_until(date(2026, 8, 5), today=today) == 5
    assert days_until(date(2026, 7, 31), today=today) == 0
    assert days_until(date(2026, 7, 28), today=today) == -3


def _freeze_utc(monkeypatch, iso: str) -> None:
    """Pin datetime.now(timezone.utc) inside utils.deadlines."""
    from utils import deadlines as dl

    frozen = datetime.fromisoformat(iso)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen if tz is None else frozen.astimezone(tz)

    monkeypatch.setattr(dl, "datetime", _Clock)


def test_today_mtl_crosses_midnight_on_montreal_time_edt(monkeypatch):
    _freeze_utc(monkeypatch, "2026-07-31T03:59:00+00:00")
    assert today_mtl() == date(2026, 7, 30)
    _freeze_utc(monkeypatch, "2026-07-31T04:01:00+00:00")
    assert today_mtl() == date(2026, 7, 31)


def test_today_mtl_crosses_midnight_on_montreal_time_est(monkeypatch):
    _freeze_utc(monkeypatch, "2026-11-15T04:59:00+00:00")
    assert today_mtl() == date(2026, 11, 14)
    _freeze_utc(monkeypatch, "2026-11-15T05:01:00+00:00")
    assert today_mtl() == date(2026, 11, 15)


def test_today_mtl_across_the_spring_forward(monkeypatch):
    _freeze_utc(monkeypatch, "2026-03-08T04:30:00+00:00")
    assert today_mtl() == date(2026, 3, 7)
    _freeze_utc(monkeypatch, "2026-03-09T04:30:00+00:00")
    assert today_mtl() == date(2026, 3, 9)


def test_today_mtl_across_the_fall_back(monkeypatch):
    _freeze_utc(monkeypatch, "2026-11-01T03:30:00+00:00")
    assert today_mtl() == date(2026, 10, 31)
    _freeze_utc(monkeypatch, "2026-11-01T05:30:00+00:00")
    assert today_mtl() == date(2026, 11, 1)


@pytest.mark.parametrize("instant, utc_day, montreal_day", [
    ("2026-07-31T01:30:00+00:00", date(2026, 7, 31), date(2026, 7, 30)),
    ("2027-01-01T03:00:00+00:00", date(2027, 1, 1), date(2026, 12, 31)),
    ("2026-11-15T18:00:00+00:00", date(2026, 11, 15), date(2026, 11, 15)),
])
def test_today_utc_is_the_utc_day_through_the_same_seam(
    monkeypatch, instant, utc_day, montreal_day,
):
    """today_utc reads the UTC calendar day (for invoice-date bounds) from the same module clock."""
    _freeze_utc(monkeypatch, instant)
    assert today_utc() == utc_day
    assert today_mtl() == montreal_day


def test_is_past_due_defaults_to_today_mtl(monkeypatch):
    """Default today reads Montréal calendar day rather than UTC."""
    _freeze_utc(monkeypatch, "2026-07-31T03:00:00+00:00")
    assert is_past_due(date(2026, 7, 30)) is False
    assert days_until(date(2026, 7, 30)) == 0


# ── Reference table: art. 83 C.p.c. ─────────────────────────────────────


COMPUTE_DEADLINE_GOLDEN = [
    ((2026, 7, 13), 1, "after", (2026, 7, 14)),
    ((2026, 7, 13), 2, "after", (2026, 7, 15)),
    ((2026, 7, 13), 4, "after", (2026, 7, 17)),
    ((2026, 7, 15), 1, "before", (2026, 7, 14)),
    ((2026, 7, 17), 4, "before", (2026, 7, 13)),
    ((2026, 7, 13), 5, "after", (2026, 7, 20)),
    ((2026, 7, 13), 6, "after", (2026, 7, 20)),
    ((2026, 7, 17), 1, "after", (2026, 7, 20)),
    ((2026, 7, 20), 2, "before", (2026, 7, 17)),
    ((2026, 7, 20), 1, "before", (2026, 7, 17)),
    ((2026, 7, 18), 0, "after", (2026, 7, 20)),
    ((2026, 7, 18), 0, "before", (2026, 7, 17)),
    ((2026, 7, 13), 0, "after", (2026, 7, 13)),
    ((2026, 6, 30), 1, "after", (2026, 7, 2)),
    ((2026, 7, 2), 1, "before", (2026, 6, 30)),
    ((2026, 6, 23), 1, "after", (2026, 6, 25)),
    ((2026, 5, 15), 3, "after", (2026, 5, 19)),
    ((2026, 5, 19), 1, "before", (2026, 5, 15)),
    ((2026, 9, 4), 1, "after", (2026, 9, 8)),
    ((2026, 10, 9), 1, "after", (2026, 10, 13)),
    ((2026, 4, 2), 1, "after", (2026, 4, 7)),
    ((2026, 4, 7), 1, "before", (2026, 4, 2)),
    ((2026, 4, 2), 2, "after", (2026, 4, 7)),
    ((2026, 12, 24), 1, "after", (2026, 12, 28)),
    ((2026, 12, 28), 2, "before", (2026, 12, 24)),
    ((2026, 12, 31), 1, "after", (2027, 1, 4)),
    ((2026, 1, 15), 30, "after", (2026, 2, 16)),
    ((2026, 3, 1), 15, "after", (2026, 3, 16)),
    ((2026, 3, 16), 15, "before", (2026, 2, 27)),
    ((2025, 3, 1), 15, "after", (2025, 3, 17)),
    ((2025, 3, 14), 10, "before", (2025, 3, 4)),
    ((2024, 2, 28), 1, "after", (2024, 2, 29)),
    ((2024, 2, 28), 2, "after", (2024, 3, 1)),
]


def test_compute_deadline_frozen_reference_table():
    """Pinned reference table for art. 83 C.p.c. deadline computation."""
    for start, delay, direction, expected in COMPUTE_DEADLINE_GOLDEN:
        got = compute_deadline(date(*start), delay, direction)
        assert got == date(*expected), (
            f"compute_deadline({start}, {delay}, {direction!r}) "
            f"= {got}, expected {date(*expected)}"
        )


# ── Art. 82 C.p.c. vs art. 2879 al. 2 C.c.Q. ─────────────────────────────


def test_art_82_days_are_procedural_holidays_every_year_on_every_weekday():
    """Dec 26 and Jan 2 are non-juridical in procedure every year, and ordinary weekdays on civil calendar."""
    seen = {(12, 26): set(), (1, 2): set()}
    for year in range(2020, 2034):
        for month, day in seen:
            d = date(year, month, day)
            seen[(month, day)].add(d.weekday())
            assert is_art_82_day(d)
            assert is_juridical_day(d, regime=PROCEDURAL) is False, d
            assert is_juridical_day(d) is False, d
            assert d in get_quebec_holidays(year, regime=PROCEDURAL), d
            assert d not in get_quebec_holidays(year, regime=CIVIL), d
            assert is_juridical_day(d, regime=CIVIL) is (d.weekday() < 5), d
    assert seen[(12, 26)] == set(range(7))
    assert seen[(1, 2)] == set(range(7))


def test_is_art_82_day_is_exactly_the_two_dates():
    assert is_art_82_day(date(2025, 12, 26))
    assert is_art_82_day(date(2026, 1, 2))
    assert not is_art_82_day(date(2025, 12, 25))
    assert not is_art_82_day(date(2025, 12, 27))
    assert not is_art_82_day(date(2026, 1, 1))
    assert not is_art_82_day(date(2026, 1, 3))


def test_june_25_is_juridical_when_june_24_is_a_sunday():
    assert date(2029, 6, 24).weekday() == 6
    for regime in (PROCEDURAL, CIVIL):
        assert is_juridical_day(date(2029, 6, 25), regime=regime) is True
        assert next_juridical_day(date(2029, 6, 24), regime=regime) == date(
            2029, 6, 25
        )


def test_both_calendars_agree_everywhere_but_the_art_82_days():
    """Procedural and civil calendars agree on every day except Dec 26 and Jan 2."""
    d = date(2020, 1, 1)
    while d < date(2031, 1, 1):
        if not is_art_82_day(d):
            assert is_juridical_day(d, regime=PROCEDURAL) == is_juridical_day(
                d, regime=CIVIL
            ), d
        d += timedelta(days=1)


def test_unknown_regime_is_refused_loudly():
    with pytest.raises(ValueError):
        is_juridical_day(date(2025, 12, 26), regime="prescription")
    with pytest.raises(ValueError):
        is_juridical_day(date(2025, 12, 27), regime="procedure")
    with pytest.raises(ValueError):
        get_quebec_holidays(2025, regime="")
    with pytest.raises(ValueError):
        add_jours_ouvrables(date(2025, 12, 23), 0, regime="civile")
    with pytest.raises(ValueError):
        effective_due(None, regime="civile")
    with pytest.raises(ValueError):
        is_past_due(None, today=date(2025, 12, 23), regime="civile")
    with pytest.raises(ValueError):
        days_until(None, today=date(2025, 12, 23), regime="civile")

ART_82_PROCEDURAL_GOLDEN = [
    ((2025, 12, 24), 2, "after", (2025, 12, 29)),
    ((2025, 12, 11), 15, "after", (2025, 12, 29)),
    ((2025, 12, 29), 3, "before", (2025, 12, 24)),
    ((2025, 12, 31), 2, "after", (2026, 1, 5)),
    ((2026, 1, 5), 3, "before", (2025, 12, 31)),
    ((2028, 12, 19), 14, "after", (2029, 1, 3)),
    ((2029, 12, 16), 10, "after", (2029, 12, 27)),
    ((2029, 12, 28), 2, "before", (2029, 12, 24)),
    ((2029, 6, 22), 3, "after", (2029, 6, 25)),
    ((2029, 6, 20), 4, "after", (2029, 6, 25)),
    ((2018, 6, 15), 10, "after", (2018, 6, 25)),
    ((2022, 12, 30), 3, "after", (2023, 1, 3)),
]


def test_compute_deadline_art_82_reference_table():
    for start, delay, direction, expected in ART_82_PROCEDURAL_GOLDEN:
        got = compute_deadline(date(*start), delay, direction)
        assert got == date(*expected), (
            f"compute_deadline({start}, {delay}, {direction!r}) "
            f"= {got}, expected {date(*expected)}"
        )


def test_civil_calendar_reports_prescription_to_the_next_jour_ouvrable():
    """Art. 2879 al. 2 C.c.Q.: prescription reports past Saturdays and art. 61(23) L.i. holidays only."""
    assert next_juridical_day(date(2025, 12, 26), regime=CIVIL) == date(2025, 12, 26)
    assert next_juridical_day(date(2025, 12, 25), regime=CIVIL) == date(2025, 12, 26)
    assert next_juridical_day(date(2025, 12, 25), regime=PROCEDURAL) == date(2025, 12, 29)
    assert next_juridical_day(date(2026, 1, 1), regime=CIVIL) == date(2026, 1, 2)
    assert next_juridical_day(date(2026, 1, 1), regime=PROCEDURAL) == date(2026, 1, 5)
    assert date(2033, 12, 25).weekday() == 6 and date(2034, 1, 1).weekday() == 6
    assert is_juridical_day(date(2033, 12, 26), regime=CIVIL) is True
    assert is_juridical_day(date(2034, 1, 2), regime=CIVIL) is True


def test_business_days_follow_the_calendar_they_are_given():
    assert add_jours_ouvrables(date(2025, 12, 23), 3, regime=CIVIL) == date(2025, 12, 29)
    assert add_jours_ouvrables(date(2025, 12, 23), 3, regime=PROCEDURAL) == date(2025, 12, 30)


def test_lateness_follows_the_calendar_of_the_deadline():
    """Lateness follows deadline's calendar (procedural prorogues Dec 26; civil prescription does not)."""
    due = date(2025, 12, 26)
    assert effective_due(due) == date(2025, 12, 29)
    assert is_past_due(due, today=date(2025, 12, 29)) is False
    assert is_past_due(due, today=date(2025, 12, 30)) is True
    assert days_until(due, today=date(2025, 12, 24)) == 5

    assert effective_due(due, regime=CIVIL) == due
    assert is_past_due(due, today=date(2025, 12, 26), regime=CIVIL) is False
    assert is_past_due(due, today=date(2025, 12, 27), regime=CIVIL) is True
    assert days_until(due, today=date(2025, 12, 24), regime=CIVIL) == 2


def test_last_action_day_is_the_last_day_the_greffe_can_receive_a_filing():
    """last_action_day uses procedural calendar because court registries are closed Dec 26 / Jan 2 (art. 82 C.p.c.)."""
    assert last_action_day(date(2025, 12, 26)) == (date(2025, 12, 24), True)
    assert last_action_day(date(2026, 1, 2)) == (date(2025, 12, 31), True)
    assert last_action_day(date(2026, 6, 17)) == (date(2026, 6, 17), False)
    assert last_action_day(date(2029, 6, 25)) == (date(2029, 6, 25), False)


class _FrozenDatetime(datetime):
    """datetime subclass with pinned now() for freezing today_mtl default."""

    _instant = None

    @classmethod
    def now(cls, tz=None):
        return cls._instant.astimezone(tz) if tz else cls._instant


def test_bande_du_soir_une_tache_due_demain_n_est_pas_en_retard(monkeypatch):
    """Evening UTC rollover does not mark a task due tomorrow Montréal as overdue."""
    from utils import deadlines as dl

    _FrozenDatetime._instant = datetime(
        2026, 8, 3, 1, 24, tzinfo=timezone.utc
    )
    monkeypatch.setattr(dl, "datetime", _FrozenDatetime)

    assert dl.today_mtl() == date(2026, 8, 2)
    due_monday = _FrozenDatetime(2026, 8, 3, tzinfo=timezone.utc)
    assert dl.is_past_due(due_monday) is False
    assert dl.days_until(due_monday) == 1


# ── Prescription callers must explicitly specify CIVIL ──────────────────

import ast
import pathlib

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent

_CALENDAR_HELPERS = frozenset({
    "is_juridical_day", "next_juridical_day", "prev_juridical_day",
    "add_jours_ouvrables", "effective_due", "is_past_due", "days_until",
    "get_quebec_holidays",
})

_PRESCRIPTION_SITES = (
    ("utils/recours.py", None),
    ("models/dossier.py", "derive_prescription"),
    ("routes/dossiers.py", "_attach_prescription_warnings"),
    ("routes/dashboard.py", "_get_prescription_alerts"),
    ("mcp/handlers.py", "_prescription_row"),
)


def _calendar_calls(node: ast.AST) -> list[tuple[str, ast.Call]]:
    calls = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            func = sub.func
            name = (func.attr if isinstance(func, ast.Attribute)
                    else getattr(func, "id", None))
            if name in _CALENDAR_HELPERS:
                calls.append((name, sub))
    return calls


def _regime_name(call: ast.Call) -> str | None:
    for kw in call.keywords:
        if kw.arg == "regime":
            value = kw.value
            return (value.attr if isinstance(value, ast.Attribute)
                    else getattr(value, "id", None))
    return None


@pytest.mark.parametrize("path, function", _PRESCRIPTION_SITES)
def test_every_prescription_site_passes_the_civil_calendar(path, function):
    tree = ast.parse((_ATHENA / path).read_text(encoding="utf-8"))
    if function is not None:
        found = [n for n in ast.walk(tree)
                 if isinstance(n, ast.FunctionDef) and n.name == function]
        assert len(found) == 1, f"{path}: {function} not found — renamed?"
        tree = found[0]
    calls = _calendar_calls(tree)
    assert calls, f"{path}:{function}: no calendar helper call left to check"
    wrong = [(name, call.lineno, _regime_name(call))
             for name, call in calls if _regime_name(call) != "CIVIL"]
    assert not wrong, (
        f"{path}:{function} calls a calendar helper without regime=CIVIL "
        f"(a prescription date — art. 2879 C.c.Q.): {wrong}"
    )


# ── today_utc: invoice dates only ───────────────────────────────────────

_SKIPPED_DIRS = {"tests", ".venv", "venv", "node_modules", "__pycache__"}


def _names_today_utc(tree: ast.AST) -> bool:
    """True when module accesses today_utc in executable code (excluding docstrings)."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(
                alias.name == "today_utc" for alias in node.names):
            return True
        if isinstance(node, ast.Name) and node.id == "today_utc":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "today_utc":
            return True
    return False


def test_today_utc_serves_invoice_dates_only():
    """today_utc is restricted to invoice-date callers; all other deadlines use today_mtl."""
    users = set()
    for path in _ATHENA.rglob("*.py"):
        relative = path.relative_to(_ATHENA)
        if _SKIPPED_DIRS & set(relative.parts):
            continue
        if relative.as_posix() == "utils/deadlines.py":
            continue
        if _names_today_utc(ast.parse(path.read_text(encoding="utf-8"))):
            users.add(relative.as_posix())
    assert users == {"models/invoice.py", "routes/invoices.py"}
