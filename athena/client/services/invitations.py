"""Read-only access to the ``portail`` invitation database.

The portal never writes Firestore (single-writer via Cloud Tasks; IAM enforces
``datastore.viewer``). Deliberately duplicates expiry/session predicates from
``models/portail_invitation`` so the portal never imports ``models``.
"""

import logging
from datetime import datetime, timezone
from functools import lru_cache
from typing import Optional

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from client.config import (
    INVITATION_MAX_RENVOIS,
    PORTAIL_DB,
    STATUTS_SESSION,
)

logger = logging.getLogger(__name__)

ACTIVE_STATUTS = ("envoyée", "ouverte")


class LectureIndisponible(Exception):
    """Read outage distinct from missing document so callers answer 503 without clearing sessions."""


@lru_cache(maxsize=1)
def _pdb() -> firestore.Client:
    return firestore.Client(database=PORTAIL_DB)


def _col():
    return _pdb().collection("invitations")


def est_expiree(invitation: dict) -> bool:
    expires_at = invitation.get("expires_at")
    if expires_at is None:
        return True
    return datetime.now(timezone.utc) >= expires_at


def est_active(invitation: dict) -> bool:
    return invitation.get("statut") in ACTIVE_STATUTS and not est_expiree(invitation)


def peut_relancer(invitation: dict) -> bool:
    """True when invitation can receive another sign-in link (within ``INVITATION_MAX_RENVOIS``)."""
    return (
        peut_televerser(invitation)
        and int(invitation.get("resend_count") or 0) < INVITATION_MAX_RENVOIS
    )


def peut_televerser(invitation: dict) -> bool:
    """True when invitation status is active/open/submitted and not expired."""
    return (
        invitation.get("statut") in STATUTS_SESSION
        and not est_expiree(invitation)
    )


def lire(inv_id: str) -> Optional[dict]:
    """Return invitation dict or None if absent; raise :class:`LectureIndisponible` on error."""
    if not inv_id:
        return None
    try:
        snap = _col().document(inv_id).get()
    except Exception:
        logger.exception("portal invitation read failed")
        raise LectureIndisponible from None
    return snap.to_dict() if snap.exists else None


def chercher_par_email(email: str, limit: int = 100) -> list[dict]:
    """Bounded single-field lookup (avoids composite index on named DB)."""
    if not email:
        return []
    try:
        snaps = (
            _col()
            .where(filter=FieldFilter("email", "==", email))
            .limit(limit)
            .stream()
        )
        return [s.to_dict() for s in snaps]
    except Exception:
        logger.exception("portal invitation email lookup failed")
        return []
