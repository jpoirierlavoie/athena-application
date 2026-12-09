"""Write-once revision snapshots: replaced prose is never lost.

Whenever prose is replaced (a note body or théorie de la cause rewrite/bloc)
or a « Théorie de la cause » note is deleted, the prior full content is
snapshotted into ``{parent_collection}/{parent_id}/revisions/{uuid4}``.
Revisions are retained even when the parent note is deleted (matching
``documents/{id}/analyses``).

:func:`build_revision` builds ``(reference, data)`` without writing; callers
must commit it atomically alongside the guarded write via
``models.concurrency.commit_document`` / ``commit_delete`` with a non-None
``expected_etag``. Documented Rule 7 exception: ``created_at`` only (append-only,
no ``etag``/``updated_at``; ``previous_etag``/``new_etag`` are payload data).
Provenance fields come from ``models.provenance``; :func:`list_revisions` fails
open (single-field ``created_at`` index, projection omits text), while
:func:`get_revision` raises on read failure and :func:`count_revisions` fails
open to ``None``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from models import aggregation_values, db, provenance
from utils.logging_setup import log_unexpected

SUBCOLLECTION = "revisions"

# Ceiling under Firestore's 1 MiB limit so oversized snapshots fail before commit.
MAX_SNAPSHOT_CHARS = 250_000

# Closed parent allowlist so privileged prose is never stored under an unread path.
VALID_PARENT_COLLECTIONS: tuple[str, ...] = ("notes",)

# What was replaced. ``content`` — a note's whole body; ``content:rewrite``
# — the théorie de la cause rewritten in one piece; ``bloc:…`` — one bloc
# of it (the heading block ``entete``, then A to H); ``content:delete`` —
# the note itself was deleted (the snapshot of the text that disappeared).
DELETE_FIELD = "content:delete"
VALID_FIELDS: tuple[str, ...] = (
    "content",
    "content:rewrite",
    "bloc:entete",
    *(f"bloc:{letter}" for letter in "ABCDEFGH"),
    DELETE_FIELD,
)

# The keys a listing returns when it leaves the text out.
_LISTING_FIELDS: tuple[str, ...] = (
    "id", "parent_collection", "parent_id", "field", "previous_length",
    "previous_etag", "new_etag", "via", "tool", "created_at",
)


class RevisionRefused(ValueError):
    """The snapshot cannot be built — nothing was staged."""


def _check_id(value: Any, name: str) -> str:
    """A document id this module may address — never a path in disguise.

    The client builds a reference from ANY string, and a ``/`` in it would
    silently address a nested document instead of refusing.
    """
    if not isinstance(value, str) or not value:
        raise RevisionRefused(f"{name} must be a non-empty string")
    if "/" in value or value in (".", "..") or (
        value.startswith("__") and value.endswith("__")
    ):
        raise RevisionRefused(f"{name} is not a valid document id")
    return value


def _check_parent(parent_collection: Any, parent_id: Any) -> tuple[str, str]:
    if parent_collection not in VALID_PARENT_COLLECTIONS:
        raise RevisionRefused(
            f"unsupported parent collection: {parent_collection!r}"
        )
    return parent_collection, _check_id(parent_id, "parent_id")


def _revisions_ref(parent_collection: str, parent_id: str):
    return (
        db.collection(parent_collection)
        .document(parent_id)
        .collection(SUBCOLLECTION)
    )


def build_revision(
    *,
    parent_collection: str,
    parent_id: str,
    field: str,
    previous_value: str,
    previous_etag: str,
    new_etag: str,
    now: datetime,
) -> tuple[Any, dict]:
    """The revision of ONE replacement, ready to stage — never written here.

    *previous_etag* is the etag of the version being replaced (``''`` for a
    legacy record written before Rule 7), *new_etag* the one the
    replacement stamps: together they chain a revision to the two versions
    it separates. For :data:`DELETE_FIELD` no version follows, so
    *new_etag* must be ``''`` — and for every other field it must not be.
    *now* must be timezone-aware (Architecture Rule 5).

    Raises :class:`RevisionRefused` — and stages nothing — on an unknown
    parent or field, an invalid id, a non-string value, or a value above
    :data:`MAX_SNAPSHOT_CHARS`.
    """
    parent_collection, parent_id = _check_parent(parent_collection, parent_id)
    if field not in VALID_FIELDS:
        raise RevisionRefused(f"unsupported revision field: {field!r}")
    if not isinstance(previous_value, str):
        raise RevisionRefused("previous_value must be a string")
    if len(previous_value) > MAX_SNAPSHOT_CHARS:
        raise RevisionRefused(
            f"previous_value exceeds {MAX_SNAPSHOT_CHARS} characters"
        )
    if not isinstance(previous_etag, str) or not isinstance(new_etag, str):
        raise RevisionRefused("previous_etag and new_etag must be strings")
    if field == DELETE_FIELD:
        if new_etag:
            # A delete writes no version: an etag here would claim one.
            raise RevisionRefused("a delete snapshot names no new version")
    elif not new_etag:
        # A replacement always stamps a fresh etag; an empty one means the
        # caller built the revision before stamping the document.
        raise RevisionRefused("new_etag must name the version written")
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise RevisionRefused("now must be a timezone-aware datetime")

    revision_id = str(uuid.uuid4())
    data = {
        "id": revision_id,
        "parent_collection": parent_collection,
        "parent_id": parent_id,
        "field": field,
        "previous_value": previous_value,
        "previous_length": len(previous_value),
        "previous_etag": previous_etag,
        "new_etag": new_etag,
        "via": provenance.current_via(),
        "tool": provenance.current_tool(),
        "created_at": now,
    }
    ref = _revisions_ref(parent_collection, parent_id).document(revision_id)
    return ref, data


def list_revisions(
    parent_collection: str,
    parent_id: str,
    *,
    limit: int = 20,
    include_values: bool = False,
) -> list[dict]:
    """The parent's revisions, newest first. Fails OPEN to ``[]``.

    One single-field ``order_by("created_at")`` over the parent's own
    subcollection: the automatic index serves it. Without
    *include_values* the snapshot text is projected away (see the module
    docstring); ``limit`` is clamped to 1..100.
    """
    try:
        parent_collection, parent_id = _check_parent(
            parent_collection, parent_id
        )
    except RevisionRefused:
        return []
    bounded = max(1, min(int(limit or 20), 100))
    try:
        query = _revisions_ref(parent_collection, parent_id)
        if not include_values:
            query = query.select(list(_LISTING_FIELDS))
        snaps = (
            query.order_by("created_at", direction="DESCENDING")
            .limit(bounded)
            .stream()
        )
        return [s.to_dict() or {} for s in snaps]
    except Exception:
        log_unexpected(
            "revision listing failed", parent_collection=parent_collection,
        )
        return []


def count_revisions(parent_collection: str, parent_id: str) -> Optional[int]:
    """How many revisions the parent holds, or ``None`` when unknown.

    ONE ``COUNT`` aggregation over the parent's own subcollection — no
    document read, no composite index (an unfiltered count needs none).
    Fails OPEN to ``None``, never ``0``: it serves a display line
    (« Versions précédentes : N » on the note page), and a failed read must
    not claim that nothing was kept.
    """
    try:
        parent_collection, parent_id = _check_parent(
            parent_collection, parent_id
        )
    except RevisionRefused:
        return None
    try:
        results = (
            _revisions_ref(parent_collection, parent_id)
            .count(alias="n")
            .get()
        )
        return int(aggregation_values(results).get("n", 0) or 0)
    except Exception:
        log_unexpected(
            "revision count failed", parent_collection=parent_collection,
        )
        return None


def get_revision(
    parent_collection: str, parent_id: str, revision_id: str,
) -> Optional[dict]:
    """One revision, text included; ``None`` when it does not exist.

    RAISES on a read failure (and :class:`RevisionRefused` on a malformed
    id): a restore works from the stored truth or not at all.
    """
    parent_collection, parent_id = _check_parent(parent_collection, parent_id)
    revision_id = _check_id(revision_id, "revision_id")
    snap = _revisions_ref(parent_collection, parent_id).document(
        revision_id
    ).get()
    if not snap.exists:
        return None
    return snap.to_dict() or {}
