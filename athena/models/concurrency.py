"""Optimistic concurrency: an edit commits only against the version it read.

Guarded writes check ``expected_etag`` inside a Firestore transaction (reads
staged before writes, retrying on ``Aborted``) and raise :class:`StaleWrite` or
:class:`Vanished` on mismatch. ``expected_etag=None`` keeps the unguarded
legacy write path.

Exceptions: ``time_entry.update_time_entry`` and ``expense.update_expense``
always guard inside a transaction to prevent racing against invoice status
flips; ``note.update_note`` self-guards whenever content changes so a revision
snapshot always commits atomically. ``''`` matches legacy rows without an etag.

Pure of model imports; uses keyed reads/writes only (no composite index).
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Optional, Sequence

from google.cloud import firestore

# The French refusal a model returns in its error list. One constant, so a
# caller can recognise the refusal (``is_stale``) without parsing French.
STALE_ETAG_ERROR = (
    "Cet élément a été modifié entre-temps — dans l'application, sur le "
    "téléphone ou par le connecteur. Vos changements n'ont PAS été "
    "enregistrés : rechargez-le, puis refaites la modification."
)


# Refusal when a write's prerequisite read fails (recognized by DAV for 503
# Retry-After and by MCP as reason ``read_unavailable``).
READ_UNAVAILABLE_ERROR = (
    "Cet élément n'a pas pu être lu — une panne passagère. Rien n'a été "
    "enregistré : réessayez dans un instant."
)


def is_read_unavailable(errors: Optional[Iterable[str]]) -> bool:
    """True when a model's error list is the failed-read refusal."""
    return READ_UNAVAILABLE_ERROR in list(errors or ())


# Returned when a fresh-UUIDv4 create RPC raised and the follow-up read-back
# also failed, so neither web nor MCP (keep_claim) retries into a duplicate.
WRITE_OUTCOME_UNCERTAIN_ERROR = (
    "L'enregistrement n'a pas pu être confirmé : il a peut-être été fait. "
    "Vérifiez-le avant de le refaire — ne le recréez pas à l'aveugle."
)

WRITE_LANDED = "landed"
WRITE_ABSENT = "absent"
WRITE_UNKNOWN = "unknown"


def is_outcome_uncertain(errors: Optional[Iterable[str]]) -> bool:
    """True when a model's error list is the uncertain-create answer."""
    return WRITE_OUTCOME_UNCERTAIN_ERROR in list(errors or ())


def settle_failed_create(ref) -> tuple[str, Optional[dict]]:
    """``(outcome, stored)`` after the write to *ref* RAISED.

    *ref* must name a document id the caller MINTED fresh for this very
    write (a uuid4): a document found there can then only be this call's —
    its write landed and only the answer was lost. :data:`WRITE_LANDED`
    with the stored dict, :data:`WRITE_ABSENT` (nothing was written), or
    :data:`WRITE_UNKNOWN` when the read-back fails too. Never raises.
    """
    try:
        snap = ref.get()
    except Exception:
        return WRITE_UNKNOWN, None
    if snap.exists:
        return WRITE_LANDED, snap.to_dict() or {}
    return WRITE_ABSENT, None


class StaleWrite(Exception):
    """The stored etag is not the one the caller read: nothing was written."""


class Vanished(Exception):
    """The document disappeared between the model's read and its commit."""


def etag_of(doc: Optional[dict]) -> str:
    """The stored etag of *doc*, ``''`` when it has none (a legacy row)."""
    return str((doc or {}).get("etag") or "")


def matches(doc: Optional[dict], expected_etag: Optional[str]) -> bool:
    """True when *doc* is the version *expected_etag* names.

    ``None`` means « the caller asserts nothing » and always matches — the
    legacy path. The models call this right after their own read, so a
    stale caller is refused before any validation runs: the useful answer
    to an outdated view is « re-read », not the first field error the
    outdated view happens to trip.
    """
    return expected_etag is None or etag_of(doc) == str(expected_etag)


def is_stale(errors: Optional[Iterable[str]]) -> bool:
    """True when a model's error list is the concurrency refusal."""
    return STALE_ETAG_ERROR in list(errors or ())


def _check_live(
    snap, expected_etag: str, read_etag: Optional[str]
) -> None:
    if not snap.exists:
        raise Vanished()
    live = etag_of(snap.to_dict())
    if live != expected_etag or (read_etag is not None and live != read_etag):
        raise StaleWrite()


def _run_checked(
    ref,
    expected_etag: str,
    read_etag: Optional[str],
    stage: Callable[[Any], None],
) -> None:
    """Re-read *ref* in a transaction, compare, then *stage* the writes.

    The client is the reference's own (``ref._client``): a transaction must
    belong to the client its references were built from, and taking it from
    the reference is what keeps a test that patches one model's ``db`` from
    reaching another client's transaction.
    """
    transaction = ref._client.transaction()

    @firestore.transactional
    def _body(txn) -> None:
        # The read comes FIRST: the real client raises ReadAfterWriteError on
        # a transactional read after a staged write, and the check is only
        # worth something if it sees the store as the commit will.
        _check_live(ref.get(transaction=txn), expected_etag, read_etag)
        stage(txn)

    _body(transaction)


def commit_document(
    ref,
    document: dict,
    *,
    expected_etag: Optional[str],
    read_etag: Optional[str] = None,
    extra_sets: Sequence[tuple[Any, dict]] = (),
) -> None:
    """Write *document* at *ref* (a full ``set()``), guarded by the etag.

    *extra_sets* commit atomically with the document on the guarded path;
    on the legacy path they write first so journal rows precede the cache.
    Raises :class:`StaleWrite` or :class:`Vanished` on the guarded path.
    """
    if expected_etag is None:
        for extra_ref, data in extra_sets:
            extra_ref.set(data)
        ref.set(document)
        return

    def _stage(txn) -> None:
        for extra_ref, data in extra_sets:
            txn.set(extra_ref, data)
        txn.set(ref, document)

    _run_checked(ref, str(expected_etag), read_etag, _stage)


def commit_delete(
    ref,
    *,
    expected_etag: Optional[str],
    read_etag: Optional[str] = None,
    extra_sets: Sequence[tuple[Any, dict]] = (),
) -> None:
    """Delete *ref*, guarded by the etag — the twin of :func:`commit_document`.

    *extra_sets* commit with the delete or not at all on the guarded path:
    the write-once snapshot of what disappears (``models/note.delete_note``
    for the théorie de la cause) must never exist without the delete, nor
    the delete without it. On the legacy path they are written first, then
    the document is deleted.

    Raises :class:`StaleWrite` or :class:`Vanished` on the guarded path;
    any other exception is a store failure, left for the caller to log.
    """
    if expected_etag is None:
        for extra_ref, data in extra_sets:
            extra_ref.set(data)
        ref.delete()
        return

    def _stage(txn) -> None:
        for extra_ref, data in extra_sets:
            txn.set(extra_ref, data)
        txn.delete(ref)

    _run_checked(ref, str(expected_etag), read_etag, _stage)


def commit_fields(
    ref,
    fields: dict,
    *,
    expected_etag: Optional[str],
    read_etag: Optional[str] = None,
) -> None:
    """Partial ``update()`` of *fields* at *ref*, guarded by the etag.

    The twin of :func:`commit_document` for the writers whose guarantee is
    the SHAPE of their write — the phase reclassifiers, which must never
    turn into a full-document ``set()``. The key set staged is exactly
    *fields*, on both paths.
    """
    if expected_etag is None:
        ref.update(fields)
        return
    _run_checked(
        ref, str(expected_etag), read_etag, lambda txn: txn.update(ref, fields)
    )
