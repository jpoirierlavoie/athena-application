"""Tests for utils/format_fr.py — French currency/date/number formatting."""

import os
import sys
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pytest

from utils.format_fr import (
    parse_cents_fr,
    parse_cents_or_none,
    format_cents_fr,
    format_cents_fr_parens,
    format_date_fr,
    format_hours_fr,
    format_rate_fr,
)

NBSP = " "


def test_currency_basic_and_nbsp_grouping():
    assert format_cents_fr(115000) == f"1{NBSP}150,00{NBSP}$"
    assert format_cents_fr(123456789) == f"1{NBSP}234{NBSP}567,89{NBSP}$"
    assert format_cents_fr(5000) == f"50,00{NBSP}$"
    assert format_cents_fr(99) == f"0,99{NBSP}$"


def test_currency_zero_never_bare():
    assert format_cents_fr(0) == f"0,00{NBSP}$"


def test_currency_negative_keeps_sign():
    assert format_cents_fr(-115000) == f"-1{NBSP}150,00{NBSP}$"


def test_currency_uses_real_nbsp_not_space():
    out = format_cents_fr(115000)
    assert " " in out
    assert "1 150" not in out


def test_parens_deduction():
    assert format_cents_fr_parens(115000) == f"(1{NBSP}150,00){NBSP}$"
    assert format_cents_fr_parens(0) == f"(0,00){NBSP}$"
    assert format_cents_fr_parens(-115000) == f"(1{NBSP}150,00){NBSP}$"


def test_rate_gst_and_qst_scales():
    assert format_rate_fr(500, 100) == f"5{NBSP}%"
    assert format_rate_fr(9975, 1000) == f"9,975{NBSP}%"


def test_rate_trims_trailing_zeros():
    assert format_rate_fr(5000, 1000) == f"5{NBSP}%"
    assert format_rate_fr(9900, 1000) == f"9,9{NBSP}%"


def test_hours_two_decimals_comma():
    assert format_hours_fr(0.5) == "0,50"
    assert format_hours_fr(2) == "2,00"
    assert format_hours_fr(12.25) == "12,25"


def test_date_long_french_and_premier():
    assert format_date_fr(date(2025, 12, 11)) == "11 décembre 2025"
    assert format_date_fr(date(2026, 5, 1)) == "1er mai 2026"


def test_date_accepts_datetime_uses_utc_calendar_date():
    # Midnight-UTC date stays UTC calendar day without Montréal shift.
    dt = datetime(2025, 12, 11, 0, 0, tzinfo=timezone.utc)
    assert format_date_fr(dt) == "11 décembre 2025"



def test_parse_cents_fr_accepts_what_a_french_keyboard_produces():
    assert parse_cents_fr("1 150,00") == 115000
    assert parse_cents_fr("1 150,00") == 115000
    assert parse_cents_fr("1 150,00") == 115000
    assert parse_cents_fr("1 150,00 $") == 115000
    assert parse_cents_fr("2874.37") == 287437
    assert parse_cents_fr("15") == 1500
    assert parse_cents_fr("0,00") == 0
    assert parse_cents_fr("  42,50  ") == 4250


def test_parse_cents_fr_round_trips_our_own_formatting():
    for cents in (0, 1, 99, 100, 115000, 287437, 1234567):
        assert parse_cents_fr(format_cents_fr(cents)) == cents


def test_parse_cents_fr_rounds_half_up_to_the_cent():
    assert parse_cents_fr("1,005") == 101
    assert parse_cents_fr("1,004") == 100


def test_parse_cents_fr_raises_rather_than_returning_zero():
    for bad in ("", "   ", "beaucoup", "--", "12,34,56", "$"):
        with pytest.raises(ValueError):
            parse_cents_fr(bad)



def test_parse_cents_or_none_accepts_every_space_variant():
    """Ensure all space variants (ASCII, NBSP, narrow NBSP) parse identically."""
    assert parse_cents_or_none("1 150,00") == 115000
    assert parse_cents_or_none("1 150,00") == 115000
    assert parse_cents_or_none("1 150,00 $") == 115000
    assert parse_cents_or_none("2874.37") == 287437


def test_parse_cents_or_none_folds_grouping_dots():
    assert parse_cents_or_none("1.234.56") == 123456


def test_parse_cents_or_none_none_never_zero():
    assert parse_cents_or_none(None) is None
    assert parse_cents_or_none("") is None
    assert parse_cents_or_none("   ") is None
    assert parse_cents_or_none("beaucoup") is None
    assert parse_cents_or_none("nan") is None
    assert parse_cents_or_none("inf") is None
    assert parse_cents_or_none("0,00") == 0


def test_parse_cents_fr_nan_raises_valueerror_not_invalidoperation():
    """Decimal('nan') constructs cleanly and quantize raises InvalidOperation; must raise ValueError."""
    for bad in ("nan", "inf", "-inf"):
        with pytest.raises(ValueError):
            parse_cents_fr(bad)
