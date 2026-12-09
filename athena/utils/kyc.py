"""Vérifications de conformité — identité et conflits d'intérêts (pure, no Firestore/Flask/models).

Shared authority for KYC statuses and provenance rules across ``models/partie.py``,
routes, MCP schemas, and coverage reporting.

Vocabulary:
* Identity: ``identifié`` (client particulars on file, art. 13–14),
  ``vérifié`` (verified with reliable independent documents, art. 20–23), or
  ``non_vérifié`` (« À faire »).
* Conflict: ``non_vérifié``, ``vérifié``, or ``conflit_détecté``.
* Retired ``exempté`` maps to ``identifié`` via ``RETIRED_STATUSES`` and
  :func:`stored_status` so legacy records remain readable without being offered.

Provenance & fail-closed rules enforced by :func:`apply_status_transition`:
* Only a status transition updates provenance (re-submitting an unchanged form
  neither confirms a presumed MCP entry nor demotes a confirmed/lawyer one).
* Transitions require an explicit ``source`` (``"juriste"`` or ``"mcp"``;
  missing/empty legacy provenance reads as ``"juriste"``).
* Lawyer transitions are decided; MCP transitions are presumed until confirmed
  and are refused if the lawyer already decided or confirmed the check.
* Transitioning to ``non_vérifié`` clears date, source, and confirmation.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

FIELD_IDENTITY = "identity_verified"
FIELD_CONFLICT = "conflict_check"
FIELDS: tuple[str, ...] = (FIELD_IDENTITY, FIELD_CONFLICT)

# The connector's name for each check (record_kyc_status's ``check``): its
# enum, its handler and its description all derive from this one mapping.
CHECK_FIELDS: dict[str, str] = {
    "identity": FIELD_IDENTITY,
    "conflict": FIELD_CONFLICT,
}

NON_VERIFIE = "non_vérifié"

# Display order for forms and schemas.
IDENTITY_STATUSES: tuple[str, ...] = ("identifié", "vérifié", "non_vérifié")
CONFLICT_STATUSES: tuple[str, ...] = ("non_vérifié", "vérifié", "conflit_détecté")
STATUSES: dict[str, tuple[str, ...]] = {
    FIELD_IDENTITY: IDENTITY_STATUSES,
    FIELD_CONFLICT: CONFLICT_STATUSES,
}

# Both ``identifié`` (art. 13–14) and ``vérifié`` (art. 20–21, required when
# handling non-fee/advance client funds) count as decided for coverage.
DECIDED: dict[str, tuple[str, ...]] = {
    FIELD_IDENTITY: ("identifié", "vérifié"),
    FIELD_CONFLICT: ("vérifié", "conflit_détecté"),
}

# A retired status → its successor (module docstring). Never offered, never
# written again; read as its successor wherever it is still stored.
RETIRED_STATUSES: dict[str, dict[str, str]] = {
    FIELD_IDENTITY: {"exempté": "identifié"},
    FIELD_CONFLICT: {},
}

SOURCE_JURISTE = "juriste"
SOURCE_MCP = "mcp"
VALID_SOURCES: tuple[str, ...] = (SOURCE_JURISTE, SOURCE_MCP)

# French labels of the statuses: the fiche's badges, the form's options and
# the connector's description. « non_vérifié » reads « À faire » for both
# checks (the key is kept: module docstring).
STATUS_LABELS: dict[str, str] = {
    "identifié": "Identifié",
    "vérifié": "Vérifié",
    "non_vérifié": "À faire",
    "conflit_détecté": "Conflit détecté",
}

# The refusals of apply_status_transition — constants, so a caller (a route,
# the connector's handler) can recognise one without parsing French.
PROVENANCE_REQUIRED = (
    "La provenance de la vérification de conformité n'est pas précisée : "
    "rien n'a été enregistré."
)
LAWYER_ATTESTATION = (
    "Seul le juriste peut modifier une vérification qu'il a consignée ou "
    "confirmée : rien n'a été enregistré."
)
INVALID_STATUS = "Statut de vérification invalide."


def date_key(field: str) -> str:
    return f"{field}_date"


def notes_key(field: str) -> str:
    return f"{field}_notes"


def source_key(field: str) -> str:
    return f"{field}_source"


def confirmed_at_key(field: str) -> str:
    return f"{field}_confirmed_at"


def confirmed_by_key(field: str) -> str:
    return f"{field}_confirmed_by"


# Every key the MODEL owns — popped from any caller payload, so neither the
# web form, a CardDAV PUT nor the connector can forge a provenance.
PROVENANCE_KEYS: tuple[str, ...] = tuple(
    key(field)
    for field in FIELDS
    for key in (date_key, source_key, confirmed_at_key, confirmed_by_key)
)


def _check_field(field: str) -> None:
    if field not in FIELDS:
        raise ValueError(f"unknown KYC field: {field!r}")


def canonical_status(field: str, value):
    """*value* with a retired status replaced by its successor.

    Anything else — a current key, an unknown string, a non-string a hand
    edit left in the store — comes back unchanged: this runs on stored data
    inside the model's readers, so it never raises on what it is given.
    """
    _check_field(field)
    if not isinstance(value, str):
        return value
    return RETIRED_STATUSES[field].get(value, value)


def choices(field: str) -> tuple[tuple[str, str], ...]:
    """``(key, label)`` for each status of *field*, in display order — the
    edit form's options and the connector's description."""
    _check_field(field)
    return tuple((key, STATUS_LABELS[key]) for key in STATUSES[field])


def stored_status(partie: Optional[dict], field: str) -> str:
    """The status the record holds — a retired key read as its successor;
    « non_vérifié » when absent (a legacy record)."""
    _check_field(field)
    raw = (partie or {}).get(field)
    if not raw:
        return NON_VERIFIE
    return canonical_status(field, str(raw))


def source_of(partie: Optional[dict], field: str) -> str:
    """``"mcp"`` or ``"juriste"`` — absent/blank reads as the lawyer."""
    _check_field(field)
    raw = str((partie or {}).get(source_key(field)) or "")
    return SOURCE_MCP if raw == SOURCE_MCP else SOURCE_JURISTE


def is_presumed(partie: Optional[dict], field: str) -> bool:
    """A decided status the connector inscribed and the lawyer has not yet
    confirmed. Presumed is NOT decided: the check stays open."""
    return (
        stored_status(partie, field) in DECIDED[field]
        and source_of(partie, field) == SOURCE_MCP
        and not (partie or {}).get(confirmed_at_key(field))
    )


def is_decided(partie: Optional[dict], field: str) -> bool:
    """A decided status the lawyer recorded — or confirmed."""
    return (
        stored_status(partie, field) in DECIDED[field]
        and not is_presumed(partie, field)
    )


def _clear_provenance(merged: dict, field: str) -> None:
    merged[date_key(field)] = None
    merged[source_key(field)] = ""
    merged[confirmed_at_key(field)] = None
    merged[confirmed_by_key(field)] = ""


def apply_status_transition(
    merged: dict,
    existing: Optional[dict],
    data: dict,
    field: str,
    *,
    source: Optional[str],
    now: datetime,
) -> Optional[str]:
    """Stamp *merged* for a submitted *field* status; return a refusal or None.

    *data* is the caller's payload (presence decides: a partial update that
    does not carry the key never touches the check), *existing* the stored
    record (``None`` on a creation), *merged* the document about to be
    written. *source* names who is deciding — ``None`` refuses any
    transition (fail closed; see the module docstring). An invalid source is
    a programming error and raises.

    Nothing is written to *merged* when a refusal is returned.
    """
    _check_field(field)
    if source is not None and source not in VALID_SOURCES:
        raise ValueError(f"unknown KYC source: {source!r}")
    if field not in data:
        return None
    new = data.get(field)
    if not new:
        # A blank value has always been left alone here (the stored date
        # included) — a form that posts nothing for the select.
        return None
    old = stored_status(existing, field)
    if new not in STATUSES[field]:
        stored = (existing or {}).get(field)
        if new == stored or (stored is not None
                             and not isinstance(stored, str)
                             and new == str(stored)):
            # A legacy value re-submitted unchanged: the edit form offers it
            # as its own option (routes/parties._form_context) — a non-string
            # a hand edit stored can only be offered and posted as its text.
            # The record keeps the STORED value as it was: *merged* holds the
            # posted one as the writer's sanitizer rewrote it, and a stored
            # « <b>vérifié</b> » stripped to « vérifié » would become a
            # decided status nobody chose. Legacy data never locks a record.
            merged[field] = stored
            return None
        return INVALID_STATUS
    changed = new != old
    if changed:
        if source is None:
            return PROVENANCE_REQUIRED
        if source == SOURCE_MCP and is_decided(existing, field):
            return LAWYER_ATTESTATION
    if new == NON_VERIFIE:
        # Clears even when unchanged so legacy records with stale dates self-heal on save.
        _clear_provenance(merged, field)
        return None
    if not changed:
        return None  # unchanged decided status: provenance untouched
    merged[date_key(field)] = now
    merged[source_key(field)] = source
    merged[confirmed_at_key(field)] = None
    merged[confirmed_by_key(field)] = ""
    return None
