"""Append-only deletion trail — the ``audit_events`` collection.

Hard deletes leave no trace in Firestore, and DAV tombstones cannot serve as a
log (they carry no type/title/dossier, fire on live drains/moves, and prune on
read). Documented Rule 7 exception: ``created_at`` only, no ``etag`` or
``updated_at`` (append-only, never DAV-exposed).

Writers live in callers (delete routes + DAV DELETE) after successful deletes,
except ``dossier_party`` and ``mandataire`` link detaches recorded best-effort
by ``update_dossier`` / ``update_partie``. Atomic multi-record deletes
(``hearing_series``, ``dossier`` with empty folders) emit one row so the
200-row ``list_recent`` window is not evicted and truncation counts stay honest.
``record_deletion`` swallows trail failures so a completed delete never turns
into an error. Read path uses a bounded ``at`` DESC single-field index with
in-Python filtering.
"""

import logging
import uuid
from datetime import datetime, timezone
from typing import Optional

from google.cloud import firestore

from models import db
from security import sanitize

logger = logging.getLogger(__name__)

COLLECTION = "audit_events"

VALID_ENTITY_TYPES = (
    "task", "hearing", "note", "document", "expense", "time_entry",
    "invoice", "partie", "protocol", "protocol_step", "folder",
    "doc_template", "dossier", "admin_transaction",
    # Atomic recurring series delete writes one row (count in snapshot_min)
    # so N occurrences do not evict list_recent's 200-row window.
    "hearing_series",
    # Link removals (record stays): recorded by the dossier/partie writers.
    "dossier_party",
    "mandataire",
    # Erased contact ID proof: stores contact entity_id and neutral title
    # (piece_identite.NEUTRAL_NAME) so typed display names do not survive.
    "piece_identite",
    # Atomic annulled accounting register pair purge; hidden from connector.
    "register_pair_purge",
)

# Filtered BEFORE list_recent's date filter and truncation flag so hidden rows
# never inflate the connector's « truncated » state.
CONNECTOR_HIDDEN_ENTITY_TYPES = frozenset({"piece_identite", "register_pair_purge"})

_FETCH_CAP = 200


def record_deletion(
    entity_type: str,
    entity_id: str,
    dossier_id: str = "",
    title: str = "",
    status: str = "",
) -> Optional[dict]:
    """Append one deletion event. Best-effort: returns None on any failure.

    Called AFTER the successful model delete — a refused delete must never
    mint a phantom event, and a trail failure must never fail the route
    (the deletion is already committed; ``log_unexpected`` would be noise
    here, a warning suffices for a lost trail row).
    """
    try:
        now = datetime.now(timezone.utc)
        event_id = str(uuid.uuid4())
        doc = {
            "id": event_id,
            "at": now,
            "entity_type": entity_type,
            "entity_id": str(entity_id or ""),
            "dossier_id": str(dossier_id or ""),
            "snapshot_min": {
                "title": sanitize(str(title or ""), max_length=300),
                "status": sanitize(str(status or ""), max_length=50),
            },
            "created_at": now,
        }
        db.collection(COLLECTION).document(event_id).set(doc)
        return doc
    except Exception as exc:
        logger.warning(
            "audit_event write failed for %s deletion: %s",
            entity_type, type(exc).__name__,
        )
        return None


def list_recent(
    entity_type: Optional[str] = None,
    dossier_id: Optional[str] = None,
    limit: int = 50,
) -> list[dict]:
    """Most recent deletions first, filters in Python over a ≤200 window.

    Fails OPEN to [] — the trail is a display aid; a read blip must never
    break the consumer. A caller needing « was X deleted » semantics must
    remember the window is bounded: an empty answer past 200 deletions is
    « not in the recent window », never « never deleted ».
    """
    try:
        query = (
            db.collection(COLLECTION)
            .order_by("at", direction=firestore.Query.DESCENDING)
            .limit(_FETCH_CAP)
        )
        rows = [snap.to_dict() for snap in query.stream()]
    except Exception as exc:
        logger.warning("audit_event read failed: %s", type(exc).__name__)
        return []
    if entity_type:
        rows = [r for r in rows if r.get("entity_type") == entity_type]
    if dossier_id:
        rows = [r for r in rows if r.get("dossier_id") == dossier_id]
    return rows[: max(0, int(limit))]
