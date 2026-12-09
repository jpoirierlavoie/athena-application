"""CTag, sync-token, and tombstone management in Firestore ``dav_sync/{collection}``.

Each collection stores ``ctag`` / ``sync_token`` (UUIDv4 regenerated on mutation)
and subcollection ``tombstones/{resource_id}`` for sync-collection 404 reporting.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from google.api_core.exceptions import AlreadyExists

from models import db
from utils.logging_setup import log_unexpected, sanitize_log_value

logger = logging.getLogger(__name__)

SYNC_COLLECTION = "dav_sync"

# Tombstones older than this are pruned opportunistically in get_tombstones_strict.
TOMBSTONE_TTL_DAYS = 30

# Collection for hearings, tasks, and notes without a dossier.
GENERAL_COLLECTION = "general"

# Dossier statuses advertised to DavX5 (single source shared with discovery and drain).
ACTIVE_DOSSIER_STATUSES: tuple[str, ...] = ("actif", "en_attente")


def collection_for(dossier_id: Optional[str]) -> str:
    """Return DAV collection name for *dossier_id* (``general`` when falsy: tasks use None, notes/hearings use "")."""
    return f"dossier:{dossier_id}" if dossier_id else GENERAL_COLLECTION


def _sync_ref(collection_name: str):
    """Return the Firestore document reference for a collection's sync data."""
    return db.collection(SYNC_COLLECTION).document(collection_name)


def _initialise_ctag(ref) -> str:
    """Create initial CTag with create(), never set(), so concurrent writers cannot overwrite a stored token."""
    ctag = str(uuid.uuid4())
    try:
        ref.create({
            "ctag": ctag,
            "sync_token": ctag,
            "updated_at": datetime.now(timezone.utc),
        })
    except AlreadyExists:
        snap = ref.get()  # propagates: never guess a token
        if not snap.exists:
            raise
        return (snap.to_dict() or {}).get("ctag", "")
    return ctag


def get_ctag(collection_name: str) -> str:
    """Return collection CTag, lazily creating the first via create() if absent; propagate read errors so blips never reset tokens."""
    ref = _sync_ref(collection_name)
    doc = ref.get()
    if doc.exists:
        return (doc.to_dict() or {}).get("ctag", "")
    return _initialise_ctag(ref)


def _tombstone_token(collection_name: str) -> str:
    """Best-effort token read for tombstone metadata; logs and falls back to "" on read failure so removals still record."""
    try:
        return get_ctag(collection_name)
    except Exception:
        log_unexpected(
            "dav tombstone token read failed",
            collection=sanitize_log_value(collection_name),
        )
        return ""


def get_ctags_bulk(names: list[str]) -> dict[str, str]:
    """Return CTags for several collections using a single batched read.

    Missing sync documents are initialised lazily with a fresh ctag,
    mirroring :func:`get_ctag`.
    """
    if not names:
        return {}
    # Propagate read failures: re-initializing missing docs on an outage would force full resyncs.
    found: dict[str, str] = {}
    refs = [_sync_ref(name) for name in names]
    for snap in db.get_all(refs):
        if snap.exists:
            found[snap.id] = (snap.to_dict() or {}).get("ctag", "")
    ctags: dict[str, str] = {}
    for name in names:
        if name not in found:
            ctags[name] = _initialise_ctag(_sync_ref(name))
            continue
        ctag = found[name]
        if not ctag:
            ctag = str(uuid.uuid4())
            _sync_ref(name).set({
                "ctag": ctag,
                "sync_token": ctag,
                "updated_at": datetime.now(timezone.utc),
            })
        ctags[name] = ctag
    return ctags


def get_sync_token(collection_name: str) -> str:
    """Return the current sync-token (same as ctag)."""
    return get_ctag(collection_name)


def bump_ctag(collection_name: str) -> str:
    """Regenerate the CTag/sync-token for a collection.  Returns new ctag."""
    ctag = str(uuid.uuid4())
    _sync_ref(collection_name).set({
        "ctag": ctag,
        "sync_token": ctag,
        "updated_at": datetime.now(timezone.utc),
    })
    return ctag


def record_tombstone(collection_name: str, resource_id: str) -> None:
    """Record a resource deletion tombstone for sync-collection 404 reporting."""
    _sync_ref(collection_name).collection("tombstones").document(
        resource_id
    ).set({
        "deleted_at": datetime.now(timezone.utc),
        "sync_token": _tombstone_token(collection_name),
    })


# Firestore caps batches at 500 ops; 450 leaves headroom.
_BATCH_CHUNK = 450


def bump_ctag_in_batch(batch, collection_name: str) -> str:
    """Stage a CTag bump in a caller-owned batch so document writes and CTag updates commit atomically."""
    ctag = str(uuid.uuid4())
    batch.set(_sync_ref(collection_name), {
        "ctag": ctag,
        "sync_token": ctag,
        "updated_at": datetime.now(timezone.utc),
    })
    return ctag


def record_tombstones_in_batch(
    batch, collection_name: str, resource_ids: list[str], sync_token: str
) -> None:
    """Stage deletion tombstones in a caller-owned batch under *sync_token* (pair with bump_ctag_in_batch)."""
    tombstones = _sync_ref(collection_name).collection("tombstones")
    now = datetime.now(timezone.utc)
    for rid in resource_ids:
        batch.set(
            tombstones.document(rid),
            {"deleted_at": now, "sync_token": sync_token},
        )


def remove_tombstones_in_batch(
    batch, collection_name: str, resource_ids: list[str]
) -> None:
    """Stage tombstone deletions in a caller-owned batch for resources re-entering a collection."""
    tombstones = _sync_ref(collection_name).collection("tombstones")
    for rid in resource_ids:
        batch.delete(tombstones.document(rid))


def update_membership(
    collection_name: str, *, present: list[str], absent: list[str]
) -> str:
    """Atomically bump CTag, drop tombstones for *present*, and record tombstones for *absent* (single batch)."""
    if len(present) + len(absent) > _BATCH_CHUNK - 1:
        raise ValueError("update_membership: too many resources for one batch")
    batch = db.batch()
    token = bump_ctag_in_batch(batch, collection_name)
    remove_tombstones_in_batch(batch, collection_name, list(present))
    record_tombstones_in_batch(batch, collection_name, list(absent), token)
    batch.commit()
    return token


def _commit_chunks_with_bump(collection_name: str, resource_ids, stage) -> str:
    """Commit *resource_ids* in chunks with the CTag bump in the final batch so failed earlier chunks leave the token unchanged."""
    ids = list(resource_ids)
    per = _BATCH_CHUNK - 1
    chunks = [ids[i:i + per] for i in range(0, len(ids), per)] or [[]]
    batches = [db.batch() for _ in chunks]
    token = bump_ctag_in_batch(batches[-1], collection_name)
    for batch, chunk in zip(batches, chunks):
        stage(batch, chunk, token)
    for batch in batches:
        batch.commit()
    return token


def record_tombstones_bulk(
    collection_name: str, resource_ids: list[str], *, bump: bool = False
) -> Optional[str]:
    """Write tombstones in chunked batches (single CTag read; write errors propagate; read error falls back to "").

    With ``bump=True``, bumps CTag in the final chunk (even if *resource_ids* is empty) and returns the new token.
    """
    if bump:
        return _commit_chunks_with_bump(
            collection_name, resource_ids,
            lambda batch, chunk, token: record_tombstones_in_batch(
                batch, collection_name, chunk, token),
        )
    if not resource_ids:
        return None
    token = _tombstone_token(collection_name)
    now = datetime.now(timezone.utc)
    tombstones = _sync_ref(collection_name).collection("tombstones")
    for start in range(0, len(resource_ids), _BATCH_CHUNK):
        batch = db.batch()
        for rid in resource_ids[start:start + _BATCH_CHUNK]:
            batch.set(
                tombstones.document(rid),
                {"deleted_at": now, "sync_token": token},
            )
        batch.commit()
    return None


def remove_tombstones_bulk(
    collection_name: str, resource_ids: list[str], *, bump: bool = False
) -> Optional[str]:
    """Delete tombstones in chunked batches (write errors propagate). With ``bump=True``, bumps CTag in the final chunk."""
    if bump:
        return _commit_chunks_with_bump(
            collection_name, resource_ids,
            lambda batch, chunk, _token: remove_tombstones_in_batch(
                batch, collection_name, chunk),
        )
    ids = list(resource_ids)
    for start in range(0, len(ids), _BATCH_CHUNK):
        batch = db.batch()
        remove_tombstones_in_batch(
            batch, collection_name, ids[start:start + _BATCH_CHUNK])
        batch.commit()
    return None


def remove_tombstone(collection_name: str, resource_id: str) -> None:
    """Remove a stale tombstone when a resource re-enters a collection (RFC 6578 forbids reporting both 200 and 404)."""
    try:
        _sync_ref(collection_name).collection("tombstones").document(
            resource_id
        ).delete()
    except Exception as exc:
        logger.warning(
            "remove_tombstone failed for %s/%s: %s",
            sanitize_log_value(collection_name), sanitize_log_value(resource_id), exc,
        )


# Relocation: moving an item between collections tombstones the old one and un-tombstones the new one (RFC 6578).

RELOCATION_OPERATIONS: tuple[str, ...] = (
    "record_tombstone", "bump_ctag", "remove_tombstone",
)


def relocation_plan(
    resource_id: str,
    *,
    old_dossier_id: Optional[str],
    new_dossier_id: Optional[str],
    created: bool = False,
) -> tuple[tuple[str, str], ...]:
    """Ordered ``(operation, collection)`` steps keyed on ``collection_for()`` (None vs "" stay in ``general``)."""
    if not resource_id:
        raise ValueError("relocation_plan needs the resource id")
    new_scope = collection_for(new_dossier_id)
    if created:
        return (("remove_tombstone", new_scope), ("bump_ctag", new_scope))
    old_scope = collection_for(old_dossier_id)
    if old_scope != new_scope:
        return (
            ("record_tombstone", old_scope),
            ("bump_ctag", old_scope),
            ("remove_tombstone", new_scope),
            ("bump_ctag", new_scope),
        )
    return (("bump_ctag", new_scope),)


def relocate_resource(
    resource_id: str,
    *,
    old_dossier_id: Optional[str],
    new_dossier_id: Optional[str],
    created: bool = False,
) -> None:
    """Execute :func:`relocation_plan` steps in order, raising on first failure (primitives resolved at call time)."""
    for operation, collection in relocation_plan(
        resource_id,
        old_dossier_id=old_dossier_id,
        new_dossier_id=new_dossier_id,
        created=created,
    ):
        if operation == "bump_ctag":
            bump_ctag(collection)
        elif operation == "record_tombstone":
            record_tombstone(collection, resource_id)
        else:
            remove_tombstone(collection, resource_id)


def get_tombstones(
    collection_name: str, since_token: Optional[str] = None
) -> list[dict]:
    """Fail-open tombstone reader (TTL-pruned, ignoring non-monotonic *since_token*); sync-collection must use :func:`get_tombstones_strict`."""
    try:
        return get_tombstones_strict(collection_name)
    except Exception as exc:
        logger.warning(
            "get_tombstones failed for %s: %s", sanitize_log_value(collection_name), exc
        )
        return []


def get_tombstones_strict(collection_name: str) -> list[dict]:
    """Strict tombstone reader for sync-collection REPORT (read errors propagate so deletions are never skipped)."""
    tombstones_ref = _sync_ref(collection_name).collection("tombstones")
    cutoff = datetime.now(timezone.utc) - timedelta(days=TOMBSTONE_TTL_DAYS)
    results = []
    for doc in tombstones_ref.stream():
        data = doc.to_dict()
        deleted_at = data.get("deleted_at")
        if deleted_at is not None and deleted_at < cutoff:
            try:
                doc.reference.delete()
            except Exception as exc:
                logger.warning(
                    "tombstone prune failed for %s/%s: %s",
                    sanitize_log_value(collection_name), doc.id, exc,
                )
            continue
        data["id"] = doc.id
        results.append(data)
    return results


def clear_tombstones(collection_name: str) -> None:
    """Remove all tombstones for a collection (housekeeping)."""
    try:
        tombstones_ref = _sync_ref(collection_name).collection("tombstones")
        for doc in tombstones_ref.stream():
            doc.reference.delete()
    except Exception as exc:
        logger.warning(
            "clear_tombstones failed for %s: %s", sanitize_log_value(collection_name), exc
        )


def delete_sync_state(collection_name: str) -> None:
    """Delete a collection's ``dav_sync`` document (ctag + sync-token).

    Used when a DAV collection ceases to exist (e.g. a dossier is deleted).
    Callers should run :func:`clear_tombstones` first — Firestore does not
    delete subcollections when the parent document is removed.
    """
    try:
        _sync_ref(collection_name).delete()
    except Exception as exc:
        logger.warning(
            "delete_sync_state failed for %s: %s",
            sanitize_log_value(collection_name), exc,
        )
