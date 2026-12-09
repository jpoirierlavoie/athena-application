"""Moving an un-invoiced time entry or disbursement to another dossier.

Shared by ``move_*`` and ``update_*``: invoiced rows are refused beforehand;
the target dossier is re-read inside the writer's transaction via ``ref._client``
for fresh label snapshots; billing ``phase`` is kept orthogonally; and partial
moves update only ``LABEL_KEYS`` plus provenance.
"""

from __future__ import annotations

from typing import Optional

DOSSIERS_COLLECTION = "dossiers"

# The keys a move writes — the dossier link and its two display snapshots.
LABEL_KEYS: tuple[str, ...] = ("dossier_id", "dossier_file_number", "dossier_title")

TARGET_REQUIRED = "Un dossier de destination est requis. Rien n'a été déplacé."
TARGET_NOT_FOUND = (
    "Le dossier de destination est introuvable. Rien n'a été déplacé."
)


def is_addressable(value: object) -> bool:
    """True when *value* can name ONE top-level document.

    The Firestore client re-splits an id on « / », so a slashed id would
    address a record DEEPER in the tree (the ``document.is_addressable_id``
    lesson). No id this application mints carries one.
    """
    return isinstance(value, str) and bool(value.strip()) and "/" not in value


def target_id(to_dossier: object) -> str:
    """The id of the dossier a caller names — ``''`` when it names none.

    *to_dossier* is the dossier record the caller resolved (only its
    ``id`` is trusted; its labels are re-read). A bare id string is
    accepted too.
    """
    if isinstance(to_dossier, dict):
        value = to_dossier.get("id")
    else:
        value = to_dossier
    value = str(value or "").strip()
    return value if is_addressable(value) else ""


def dossier_label(row: dict) -> str:
    """How a refusal names the dossier a row is filed under — its file
    number, else its id (never its title, which can carry a client name)."""
    return str(row.get("dossier_file_number") or row.get("dossier_id") or "—")


def from_mismatch_error(row: dict) -> str:
    """The refusal of a move whose « from » dossier is not the stored one —
    the caller's view is out of date."""
    return (
        "Cet élément n'est plus au dossier indiqué : il est au dossier "
        f"« {dossier_label(row)} ». Rien n'a été déplacé — relisez-le, puis "
        "refaites le déplacement."
    )


def target_fields(transaction, entry_ref, dossier_id: str) -> Optional[dict]:
    """The target dossier's link and labels, read THROUGH *transaction*.

    ``None`` when the dossier does not exist (or *dossier_id* cannot name
    one). A read failure propagates — the writer's transaction then fails
    as a store error, never as « introuvable ».
    """
    if not is_addressable(dossier_id):
        return None
    ref = entry_ref._client.collection(DOSSIERS_COLLECTION).document(dossier_id)
    snap = ref.get(transaction=transaction)
    if not snap.exists:
        return None
    dossier = snap.to_dict() or {}
    return {
        "dossier_id": dossier_id,
        "dossier_file_number": str(dossier.get("file_number") or ""),
        "dossier_title": str(dossier.get("title") or ""),
    }
