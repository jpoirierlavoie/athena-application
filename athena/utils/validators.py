"""Input validation and normalization for contact data."""

import re
from typing import Optional


# ── Phone Numbers ────────────────────────────────────────────────────────

def normalize_phone(raw: str, default_country: str = "+1") -> Optional[str]:
    """Normalize a phone number to E.164 format.

    Rules:
    - Strip all non-digit characters except leading +
    - If starts with +, keep as-is (international number)
    - If starts with 1 and is 11 digits, prepend +
    - If 10 digits (North American), prepend +1
    - If 7 digits (local), prepend +1514 (Montreal area code)
    - Return None if the result doesn't match a valid pattern

    Examples:
        "(514) 555-1234"  → "+15145551234"
        "514-555-1234"    → "+15145551234"
        "5145551234"      → "+15145551234"
        "+33 1 42 68 53 00" → "+33142685300"
        "555-1234"        → "+15145551234"
        "1-800-555-1234"  → "+18005551234"
        ""                → None
        "abc"             → None

    Returns:
        E.164 formatted string (e.g., "+15145551234") or None if invalid.
    """
    if not raw or not raw.strip():
        return None

    stripped = raw.strip()

    if stripped.startswith("+"):
        # International — strip all non-digits after the +
        digits = re.sub(r"\D", "", stripped[1:])
        e164 = f"+{digits}"
    else:
        digits = re.sub(r"\D", "", stripped)
        if len(digits) == 11 and digits.startswith("1"):
            e164 = f"+{digits}"
        elif len(digits) == 10:
            e164 = f"+1{digits}"
        elif len(digits) == 7:
            e164 = f"+1514{digits}"
        else:
            return None

    # E.164: + followed by 8–15 digits
    if re.match(r"^\+\d{8,15}$", e164):
        return e164
    return None


def format_phone_display(e164: str) -> str:
    """Format an E.164 phone number for display.

    Rules:
    - Canadian/US (+1AAABBBCCCC): "+1 (AAA) BBB-CCCC"
    - Other: return as-is
    - If not a valid E.164 string, return as-is
    """
    if not e164 or not e164.startswith("+"):
        return e164

    if e164.startswith("+1") and len(e164) == 12:
        area = e164[2:5]
        exchange = e164[5:8]
        number = e164[8:12]
        return f"+1 ({area}) {exchange}-{number}"

    return e164


def validate_phone(raw: str) -> tuple[Optional[str], Optional[str]]:
    """Validate and normalize a phone number.

    Returns (normalized_value, error_message).
    If valid: ("+15145551234", None)
    If invalid: (None, "Numéro de téléphone invalide.")
    If empty: (None, None) — empty is acceptable for optional fields
    """
    if not raw or not raw.strip():
        return None, None
    normalized = normalize_phone(raw)
    if normalized:
        return normalized, None
    return None, "Numéro de téléphone invalide."


# ── Email ────────────────────────────────────────────────────────────────

# RFC 5321 §4.5.3.1.3 caps a forward-path at 254 usable chars; kept alongside
# the linear scan below as defense-in-depth on public inputs (e.g. /api/renvoi).
# Never truncate over-long addresses.
EMAIL_MAX_LENGTH = 254

# Single character class with no quantifier (cannot backtrack; preserves exact
# `\s` semantics over str.isspace()). Tripwired against `.` in tests.
_WHITESPACE_RE = re.compile(r"\s")


def normalize_email(raw: str) -> Optional[str]:
    """Normalize and validate basic ``local@domain.tld`` shape linearly (CWE-1333).

    Enforces RFC 5321 length cap and checks absence of ``\\s`` or multiple ``@``
    in one linear pass (avoids polynomial ReDoS from backtracking regexes and
    trailing-newline matching under Python ``$``), without attempting full
    RFC 5322 parsing.
    """
    if not raw:
        return None
    normalized = raw.strip().lower()
    if not normalized:
        return None
    if len(normalized) > EMAIL_MAX_LENGTH:
        return None
    if _WHITESPACE_RE.search(normalized):
        return None
    local, at, domain = normalized.partition("@")
    if not at or not local or "@" in domain:
        return None
    # `domain[1:-1]` is exactly `[^@\s]+\.[^@\s]+`: a dot with at least one
    # character before it and at least one after.
    if "." not in domain[1:-1]:
        return None
    return normalized


def validate_email(raw: str) -> tuple[Optional[str], Optional[str]]:
    """Validate and normalize an email.

    Returns (normalized_value, error_message).
    If valid: ("user@example.com", None)
    If invalid: (None, "Adresse courriel invalide.")
    If empty: (None, None)
    """
    if not raw or not raw.strip():
        return None, None
    normalized = normalize_email(raw)
    if normalized:
        return normalized, None
    return None, "Adresse courriel invalide."


# ── Postal Code ──────────────────────────────────────────────────────────

_CANADIAN_COUNTRY_VALUES = {"ca", "can", "canada"}
_AMERICAN_COUNTRY_VALUES = {"us", "usa", "états-unis", "etats-unis", "united states"}


def normalize_postal_code(raw: str, country: str = "Canada") -> Optional[str]:
    """Normalize a postal code.

    Canadian format: "A1A 1A1" (letter-digit-letter space digit-letter-digit)
    - Strip whitespace, uppercase
    - If 6 chars without space, insert space after 3rd char
    - Validate pattern

    US format: "12345" or "12345-6789"

    Other countries: return stripped/uppercased as-is (no validation).

    Recognizes both legacy two-letter codes ("CA"/"US") and full names
    ("Canada", "États-Unis", …) for the *country* argument.
    """
    if not raw:
        return None
    stripped = raw.strip().upper()
    if not stripped:
        return None

    country_key = (country or "").strip().lower()

    if country_key in _CANADIAN_COUNTRY_VALUES:
        no_space = stripped.replace(" ", "")
        if len(no_space) == 6:
            formatted = f"{no_space[:3]} {no_space[3:]}"
            if re.match(r"^[A-Z]\d[A-Z] \d[A-Z]\d$", formatted):
                return formatted
        return None

    if country_key in _AMERICAN_COUNTRY_VALUES:
        if re.match(r"^\d{5}(-\d{4})?$", stripped):
            return stripped
        return None

    return stripped


def validate_postal_code(
    raw: str, country: str = "Canada"
) -> tuple[Optional[str], Optional[str]]:
    """Validate and normalize a postal code.

    Returns (normalized_value, error_message).
    If valid: ("H2T 1S6", None)
    If invalid: (None, "Code postal invalide.")
    If empty: (None, None)
    """
    if not raw or not raw.strip():
        return None, None
    normalized = normalize_postal_code(raw, country)
    if normalized:
        return normalized, None
    return None, "Code postal invalide."


# ── Address Defaults ─────────────────────────────────────────────────────

DEFAULT_COUNTRY = "Canada"
DEFAULT_PROVINCE = "Québec"
DEFAULT_CITY = "Montréal"

# Legacy two-letter codes are migrated to full names on the next save so the
# stored value matches the rest of the address (which is already long-form).
_LEGACY_COUNTRY_MAP = {"CA": "Canada", "US": "États-Unis"}
_LEGACY_PROVINCE_MAP = {
    "QC": "Québec",
    "ON": "Ontario",
    "BC": "Colombie-Britannique",
    "AB": "Alberta",
    "MB": "Manitoba",
    "SK": "Saskatchewan",
    "NB": "Nouveau-Brunswick",
    "NS": "Nouvelle-Écosse",
    "PE": "Île-du-Prince-Édouard",
    "NL": "Terre-Neuve-et-Labrador",
    "YT": "Yukon",
    "NT": "Territoires du Nord-Ouest",
    "NU": "Nunavut",
}


def apply_address_defaults(data: dict, prefix: str = "address") -> dict:
    """Apply sensible defaults to address fields if they are empty.

    Args:
        data: The form data dict (mutated in place).
        prefix: The address field prefix ("address" for personal,
                "work_address" for professional).

    Behavior:
    - Always migrates legacy 2-letter codes to full names ("CA" → "Canada",
      "QC" → "Québec", …) so storage stays consistent.
    - Applies city/province/country defaults ONLY when a street is present so an
      addressless contact stays blank instead of acquiring a « (Québec) Canada » stub.
    """
    country_key = f"{prefix}_country"
    province_key = f"{prefix}_province"
    city_key = f"{prefix}_city"
    street_key = f"{prefix}_street"

    raw_country = (data.get(country_key) or "").strip()
    if raw_country.upper() in _LEGACY_COUNTRY_MAP:
        data[country_key] = _LEGACY_COUNTRY_MAP[raw_country.upper()]

    raw_province = (data.get(province_key) or "").strip()
    if raw_province.upper() in _LEGACY_PROVINCE_MAP:
        data[province_key] = _LEGACY_PROVINCE_MAP[raw_province.upper()]

    # No street → no address at all: apply NO default (avoid the stub).
    if not (data.get(street_key) or "").strip():
        return data

    if not (data.get(country_key) or "").strip():
        data[country_key] = DEFAULT_COUNTRY

    country = (data.get(country_key) or "").strip()

    if country == DEFAULT_COUNTRY and not (data.get(province_key) or "").strip():
        data[province_key] = DEFAULT_PROVINCE

    province = (data.get(province_key) or "").strip()

    if province == DEFAULT_PROVINCE and not (data.get(city_key) or "").strip():
        data[city_key] = DEFAULT_CITY

    return data
