"""Single authority for firm metadata in the ``cabinet.*`` template catalog shape.

Reads live values from ``settings/cabinet`` via fail-open ``get_cabinet``,
falling back to ``Config.FIRM_*``, so callers always receive a complete dict and
never raise. Stored phones are E.164 for validation and formatted to local
display form here once for client-facing surfaces.

``organisation`` is the firm's name; ``nom`` is the lawyer's. Fall back from
``organisation`` to ``nom``, never the reverse.
"""

from utils.validators import format_phone_display

# Keys every consumer may rely on. Exported so a test can pin the set by
# derivation instead of a hand-written literal that decays.
CABINET_KEYS: tuple[str, ...] = (
    "nom",
    "organisation",
    "adresse_civique",
    "ville",
    "province",
    "code_postal",
    "telephone",
    "telecopieur",
    "courriel",
    "gst_number",
    "qst_number",
)


def display_phone(e164: str) -> str:
    """E.164 -> local display form, keeping unnormalized non-``+`` inputs as typed."""
    if not e164:
        return ""
    try:
        shown = format_phone_display(e164)
    except Exception:
        return e164
    return shown.removeprefix("+1 ")


def cabinet_dict() -> dict:
    # Lazy import: models/__init__.py builds the Firestore client at import,
    # so a module-level import would make this module un-importable by the
    # pure tests that only exercise the formatting above.
    from models.settings import get_cabinet

    cab = get_cabinet()

    street = cab.get("address_street") or ""
    unit = cab.get("address_unit") or ""
    if unit:
        street = f"{street}, {unit}" if street else unit

    return {
        "nom": cab.get("nom") or "",
        "organisation": cab.get("organisation") or "",
        "adresse_civique": street,
        "ville": cab.get("address_city") or "",
        "province": cab.get("address_province") or "",
        "code_postal": cab.get("address_postal_code") or "",
        "telephone": display_phone(cab.get("telephone") or ""),
        "telecopieur": display_phone(cab.get("telecopieur") or ""),
        "courriel": cab.get("courriel") or "",
        "gst_number": cab.get("gst_number") or "",
        "qst_number": cab.get("qst_number") or "",
    }
