"""Unit tests for utils.recours (prescription deadline + value class)."""

from datetime import datetime, timezone

import pytest

from utils.deadlines import CIVIL, PROCEDURAL, is_juridical_day
from utils.recours import (
    PRESCRIPTION_LABELS,
    PRESCRIPTION_PERIODS,
    VALID_PRESCRIPTION_TYPES,
    _add_months,
    _add_period,
    _add_years,
    compute_class,
    compute_date_pour_agir,
    prescription_period,
)


def _d(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, day, tzinfo=timezone.utc)


def _cents(dollars: float) -> int:
    return int(round(dollars * 100))


# ── compute_class ────────────────────────────────────────────────────────
def test_class_none_value_is_none():
    assert compute_class(None) is None


def test_class_one_cent_is_class_I():
    assert compute_class(_cents(0.01)) == "I"


def test_class_I_upper_bound_inclusive():
    assert compute_class(_cents(15_000)) == "I"


def test_class_II_starts_one_cent_over():
    assert compute_class(_cents(15_000.01)) == "II"


def test_class_II_upper_bound_inclusive():
    assert compute_class(_cents(85_000)) == "II"


def test_class_III_starts_one_cent_over():
    assert compute_class(_cents(85_000.01)) == "III"


def test_class_III_upper_bound_inclusive():
    assert compute_class(_cents(300_000)) == "III"


def test_class_IV_above_top():
    assert compute_class(_cents(300_000.01)) == "IV"
    assert compute_class(_cents(1_000_000)) == "IV"


# ── prescription_period ──────────────────────────────────────────────────
def test_period_known_types():
    assert prescription_period("1_an") == (1, "ans")
    assert prescription_period("3_ans") == (3, "ans")
    assert prescription_period("10_ans") == (10, "ans")
    assert prescription_period("30_ans") == (30, "ans")


def test_period_carries_sub_year_units():
    assert prescription_period("90_jours") == (90, "jours")
    assert prescription_period("45_jours") == (45, "jours")
    assert prescription_period("6_mois") == (6, "mois")
    assert prescription_period("3_mois") == (3, "mois")


def test_period_none_for_open_ended_or_unknown():
    assert prescription_period("imprescriptible") is None
    assert prescription_period("autre") is None
    assert prescription_period("") is None
    assert prescription_period("bogus") is None


def test_every_period_unit_is_dispatchable():
    for key, (_label, period) in PRESCRIPTION_PERIODS.items():
        if period is None:
            continue
        amount, unit = period
        assert amount > 0, key
        assert unit in ("jours", "mois", "ans"), key
        assert _add_period(_d(2026, 1, 15), amount, unit) is not None


def test_add_period_rejects_an_unknown_unit():
    with pytest.raises(ValueError):
        _add_period(_d(2026, 1, 15), 3, "semaines")


# ── compute_date_pour_agir ───────────────────────────────────────────────
def test_deadline_none_when_no_start_date():
    assert compute_date_pour_agir(None, "3_ans") is None


def test_deadline_none_when_imprescriptible():
    assert compute_date_pour_agir(_d(2020, 1, 15), "imprescriptible") is None


def test_deadline_none_when_autre_or_unset():
    assert compute_date_pour_agir(_d(2020, 1, 15), "autre") is None
    assert compute_date_pour_agir(_d(2020, 1, 15), "") is None


def test_deadline_extends_forward_off_a_sunday():
    assert compute_date_pour_agir(_d(2020, 1, 15), "3_ans") == _d(2023, 1, 16)


def test_deadline_extends_forward_off_a_holiday():
    assert compute_date_pour_agir(_d(2021, 1, 1), "3_ans") == _d(2024, 1, 2)
    assert not is_juridical_day(_d(2024, 1, 2).date(), regime=PROCEDURAL)


def test_deadline_on_a_weekday_is_unchanged():
    assert compute_date_pour_agir(_d(2020, 2, 29), "3_ans") == _d(2023, 2, 28)


def test_deadline_result_is_always_juridical():
    for start, ptype in [
        (_d(2020, 1, 15), "3_ans"),
        (_d(2021, 1, 1), "3_ans"),
        (_d(2024, 6, 1), "1_an"),
        (_d(2020, 3, 10), "10_ans"),
        (_d(1995, 12, 31), "30_ans"),
    ]:
        result = compute_date_pour_agir(start, ptype)
        assert result is not None
        # Prescription prorogation uses CIVIL calendar (art. 2879 C.c.Q.).
        assert is_juridical_day(result.date(), regime=CIVIL)


def test_prescription_ignores_the_art_82_days():
    """Art. 2879 al. 2 C.c.Q. reports only past Saturdays and art. 61(23) L.i. holidays, not Dec 26 / Jan 2 (art. 82 C.p.c.)."""
    assert compute_date_pour_agir(_d(2022, 12, 26), "3_ans") == _d(2025, 12, 26)
    assert compute_date_pour_agir(_d(2023, 1, 2), "3_ans") == _d(2026, 1, 2)
    assert compute_date_pour_agir(_d(2022, 12, 25), "3_ans") == _d(2025, 12, 26)


def test_prescription_has_no_sunday_substitute_days():
    """Art. 61(23) L.i. provides a Sunday substitute for July 1 only, not June 24, Dec 25, or Jan 1."""
    assert compute_date_pour_agir(_d(2026, 6, 25), "3_ans") == _d(2029, 6, 25)
    assert compute_date_pour_agir(_d(2030, 12, 26), "3_ans") == _d(2033, 12, 26)
    assert compute_date_pour_agir(_d(2031, 1, 2), "3_ans") == _d(2034, 1, 2)
    assert compute_date_pour_agir(_d(2015, 7, 1), "3_ans") == _d(2018, 7, 3)


def test_deadline_preserves_utc_tzinfo():
    result = compute_date_pour_agir(_d(2020, 1, 15), "3_ans")
    assert result is not None and result.tzinfo == timezone.utc


# ── _add_years (both leap-year branches) ─────────────────────────────────
def test_add_years_clamps_to_feb_28_in_common_year():
    assert _add_years(_d(2020, 2, 29), 3) == _d(2023, 2, 28)


def test_add_months_clamps_to_the_target_months_last_day():
    assert _add_months(_d(2026, 1, 31), 1) == _d(2026, 2, 28)
    assert _add_months(_d(2026, 3, 31), 1) == _d(2026, 4, 30)


def test_add_months_clamps_onto_a_leap_february():
    assert _add_months(_d(2024, 1, 31), 1) == _d(2024, 2, 29)


def test_add_months_rolls_over_the_year():
    assert _add_months(_d(2026, 11, 15), 3) == _d(2027, 2, 15)
    assert _add_months(_d(2026, 12, 1), 12) == _d(2027, 12, 1)
    assert _add_months(_d(2026, 6, 30), 9) == _d(2027, 3, 30)


def test_add_period_days_crosses_month_and_year_ends():
    assert _add_period(_d(2026, 1, 1), 90, "jours") == _d(2026, 4, 1)
    assert _add_period(_d(2026, 12, 15), 30, "jours") == _d(2027, 1, 14)


def test_days_and_months_are_not_interchangeable():
    assert _add_period(_d(2026, 12, 1), 90, "jours") == _d(2027, 3, 1)
    assert _add_period(_d(2026, 12, 1), 3, "mois") == _d(2027, 3, 1)
    assert _add_period(_d(2026, 1, 1), 90, "jours") == _d(2026, 4, 1)
    assert _add_period(_d(2026, 1, 1), 3, "mois") == _d(2026, 4, 1)
    assert _add_period(_d(2026, 7, 1), 90, "jours") == _d(2026, 9, 29)
    assert _add_period(_d(2026, 7, 1), 3, "mois") == _d(2026, 10, 1)


def test_deadline_for_a_days_period_is_juridical():
    assert compute_date_pour_agir(_d(2026, 1, 29), "45_jours") == _d(2026, 3, 16)


def test_deadline_for_a_months_period_is_juridical():
    result = compute_date_pour_agir(_d(2026, 6, 25), "6_mois")
    assert result is not None and is_juridical_day(result.date())
    assert result > _d(2026, 12, 25)


def test_add_years_keeps_feb_29_when_target_is_leap():
    assert _add_years(_d(2020, 2, 29), 4) == _d(2024, 2, 29)


# ── reference tables ─────────────────────────────────────────────────────
def test_labels_and_valid_types_include_empty_state():
    assert "" in VALID_PRESCRIPTION_TYPES
    assert PRESCRIPTION_LABELS[""] == "Non définie"
    for key in ("1_an", "3_ans", "10_ans", "30_ans", "imprescriptible", "autre"):
        assert key in VALID_PRESCRIPTION_TYPES
        assert key in PRESCRIPTION_LABELS


# ── compute_date_pour_agir stability contract ───────────────────────────
def test_compute_date_pour_agir_signature_unchanged():
    """Signature of compute_date_pour_agir is relied upon by compute_echeances."""
    import inspect

    sig = inspect.signature(compute_date_pour_agir)
    assert list(sig.parameters) == ["droit_action_date", "prescription_type"]


def test_compute_date_pour_agir_sample_grid_unchanged():
    grid = [
        ((2026, 7, 18), "3_ans", (2029, 7, 18)),
        ((2025, 1, 31), "3_mois", (2025, 4, 30)),
        ((2025, 1, 31), "1_an", (2026, 2, 2)),
        ((2024, 2, 29), "1_an", (2025, 2, 28)),
        ((2024, 2, 29), "3_ans", (2027, 3, 1)),
        ((2026, 5, 14), "90_jours", (2026, 8, 12)),
    ]
    for (sy, sm, sd), p_type, (ey, em, ed) in grid:
        assert compute_date_pour_agir(_d(sy, sm, sd), p_type) == _d(ey, em, ed), (
            (sy, sm, sd), p_type
        )
