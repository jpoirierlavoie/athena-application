"""DavX5 address book sync after contact writes/deletes.

Maintains ``dav_sync/parties`` membership (excluding ``PHONE_EXCLUDED_ROLES``
suppliers) by recording/removing tombstones and bumping CTag in one commit.
Every contact write/delete site must call :func:`apres_ecriture_contact` or
:func:`apres_suppression_contact` instead of a bare ``bump_ctag("parties")``.
"""

from __future__ import annotations

from dav.sync import update_membership
from utils.contact_roles import in_address_book

COLLECTION = "parties"


def apres_ecriture_contact(*parties: dict | None) -> str:
    """Update address-book membership for *parties* and bump CTag in one commit."""
    present: list[str] = []
    absent: list[str] = []
    for partie in parties:
        partie_id = (partie or {}).get("id")
        if not partie_id:
            continue
        (present if in_address_book(partie) else absent).append(partie_id)
    return update_membership(COLLECTION, present=present, absent=absent)


def apres_suppression_contact(partie_id: str) -> str:
    """Record a deleted contact's tombstone and bump CTag in one commit."""
    return update_membership(COLLECTION, present=[], absent=[partie_id])
