"""Time entry Firestore CRUD and summary functions."""

import logging
import math
import uuid
from datetime import datetime, timezone
from typing import Optional

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from models import aggregation_values, billing_move, concurrency, db, full_reads, provenance
from models.record_ids import is_addressable_id
from pagination import PAGE_SIZE, decode_cursor, encode_cursor
from security import sanitize
from utils import phases
from utils.logging_setup import log_unexpected, sanitize_log_value

logger = logging.getLogger(__name__)

# Firestore collection path
COLLECTION = "timeentries"

# Rows per create_time_entries_bulk call — ONE Firestore batch, all or nothing.
# Kept aligned with models.expense.BULK_CREATE_MAX and mcp.tools.ENTRY_BULK_MAX.
BULK_CREATE_MAX = 50

# Quick-select description chips (French)
QUICK_DESCRIPTIONS = (
    "Appel téléphonique",
    "Correspondance",
    "Rédaction",
    "Recherche juridique",
    "Audience",
    "Révision",
    "Rencontre client",
    "Préparation",
    "Déplacement",
    "Négociation",
)

# Phase-of-litigation vocabulary lives in utils/phases.py (shared single source).
VALID_PHASES = phases.VALID_PHASES
VALID_SOUS_PHASES = phases.VALID_SOUS_PHASES
PHASE_LABELS = phases.PHASE_LABELS
SOUS_PHASE_LABELS = phases.SOUS_PHASE_LABELS

# Keys :func:`update_time_entry` never takes from its caller. ``invoiced`` /
# ``invoice_id`` are the billing link, written by ``models.invoice`` alone
# (``create_invoice`` sets it, ``void_invoice`` releases it): a caller's
# ``False`` would un-bill work that stays on an invoice, a ``True`` would
# mark it billed with no line item behind it. A forwarded ``id`` would
# corrupt the FIELD without moving the document. The rest is the write's
# own stamp, which ``models.provenance`` owns. No caller passes any of them
# today (the web form and the connector build their payloads key by key);
# this is what keeps it true for the next one.
_PROTECTED_ON_UPDATE = frozenset({
    "id", "invoiced", "invoice_id",
    "created_at", "created_via",
    "updated_at", "updated_via", "mcp_updated_at", "etag",
})


class _Refused(Exception):
    """A refusal raised inside a write transaction — nothing is written.

    ``errors`` is the French list the ``(doc, errors)`` convention returns.
    """

    def __init__(self, errors: list[str]) -> None:
        super().__init__(errors[0] if errors else "")
        self.errors = errors


def _default_doc() -> dict:
    """Return a dict with every time entry field set to its default value."""
    return {
        "id": "",
        "dossier_id": "",
        "dossier_file_number": "",
        "dossier_title": "",
        "date": None,
        "description": "",
        # "" = non renseignée (legacy docs are not backfilled)
        "phase": "",
        "sous_phase": "",
        "hours": 0.0,
        "rate": 0,          # cents
        "amount": 0,        # cents (computed: hours * rate)
        "billable": True,
        "invoiced": False,
        "invoice_id": None,
        # Durable deduplication anchor for imported historical records
        # ("" otherwise); never serialized to vCard or iCal.
        "legacy_ref": "",
        "created_at": None,
        "updated_at": None,
        "etag": "",
    }


def _sanitize_data(data: dict) -> dict:
    """Sanitize all string values in *data*."""
    out: dict = {}
    for key, val in data.items():
        if isinstance(val, str):
            out[key] = sanitize(val, max_length=2000)
        else:
            out[key] = val
    return out


def _compute_amount(hours: float, rate: int) -> int:
    """Compute amount in cents from hours and rate (cents)."""
    product = hours * rate
    # Guard against NaN/Infinity (int(round(...)) would raise or corrupt totals)
    if not math.isfinite(product):
        return 0
    return int(round(product))


def _compute_entry_amount(hours: float, rate: int, billable: bool) -> int:
    """Return the calculated cost in cents for a time entry.

    Unbillable time carries no billable value: when *billable* is false the
    calculated cost is always 0, regardless of hours × rate. Zeroing it at
    write time keeps the stored amount, the /temps list totals, the CSV/PDF
    exports and the on-screen display consistent — and, together with the
    ``billable == True`` filter on :func:`get_unbilled_totals`, keeps
    unbillable time out of the dashboard's unbilled tracker entirely.
    """
    if not billable:
        return 0
    return _compute_amount(hours, rate)


def _validate(data: dict) -> list[str]:
    """Return a list of validation error messages (empty = valid)."""
    errors: list[str] = []

    if not data.get("dossier_id", "").strip():
        errors.append("Un dossier doit être associé à cette entrée de temps.")

    if not data.get("date"):
        errors.append("La date est requise.")

    if not data.get("description", "").strip():
        errors.append("La description est requise.")

    # math.isfinite rejects NaN/Infinity (NaN passes "<= 0" comparisons)
    hours = data.get("hours", 0)
    if not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
        errors.append("Le nombre d'heures doit être supérieur à zéro.")

    rate = data.get("rate", 0)
    if not isinstance(rate, (int, float)) or not math.isfinite(rate) or rate < 0:
        errors.append("Le taux horaire ne peut pas être négatif.")

    amount = data.get("amount", 0)
    if not isinstance(amount, (int, float)) or not math.isfinite(amount) or amount < 0:
        errors.append("Le montant calculé est invalide.")

    errors.extend(phases.validate_pair(data))

    return errors


# CRUD


def _prepare_create(data: dict) -> tuple[dict, list[str]]:
    """The create pipeline up to the write — merged onto the defaults,
    sanitized, amount computed, sub-phase defaulted, validated. Shared by
    :func:`create_time_entry` and :func:`create_time_entries_bulk`, so one
    entry and a batch of them obey the SAME rules by construction."""
    merged = {**_default_doc(), **_sanitize_data(data)}
    merged["amount"] = _compute_entry_amount(
        merged.get("hours", 0), merged.get("rate", 0), bool(merged.get("billable"))
    )
    phases.apply_sous_phase_default(merged)
    return merged, _validate(merged)


def create_time_entry(data: dict) -> tuple[Optional[dict], list[str]]:
    """Validate, generate IDs, write to Firestore. Returns (doc, errors)."""
    merged, errors = _prepare_create(data)
    if errors:
        return None, errors

    now = datetime.now(timezone.utc)
    entry_id = str(uuid.uuid4())

    merged["id"] = entry_id
    provenance.stamp_create(merged, now)

    ref = db.collection(COLLECTION).document(entry_id)
    try:
        ref.set(merged)
    except Exception:
        log_unexpected("time entry write failed")
        # Fresh id: read back to settle uncertain commit outcomes.
        outcome, _stored = concurrency.settle_failed_create(ref)
        if outcome == concurrency.WRITE_UNKNOWN:
            return None, [concurrency.WRITE_OUTCOME_UNCERTAIN_ERROR]
        if outcome == concurrency.WRITE_ABSENT:
            return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."]
    provenance.note_commit(COLLECTION, entry_id)

    return merged, []


def create_time_entries_bulk(
    rows: list[dict],
) -> tuple[list[dict], list[str]]:
    """Create up to :data:`BULK_CREATE_MAX` entries in ONE atomic batch.

    All rows validate via :func:`_prepare_create` before writing (errors prefix
    ``entries[i] : …``). Commits fresh UUIDv4 IDs in one ``db.batch()``; on
    exception, settles the outcome by reading back the first minted ID.
    Returns ``(docs, errors)``.
    """
    if not rows:
        return [], ["Aucune entrée de temps à créer."]
    if len(rows) > BULK_CREATE_MAX:
        return [], [
            f"Au plus {BULK_CREATE_MAX} entrées de temps par lot "
            f"({len(rows)} reçues)."
        ]
    prepared: list[dict] = []
    errors: list[str] = []
    for index, data in enumerate(rows):
        merged, row_errors = _prepare_create(data)
        errors.extend(f"entries[{index}] : {e}" for e in row_errors)
        prepared.append(merged)
    if errors:
        return [], errors

    now = datetime.now(timezone.utc)
    docs: list[dict] = []
    for merged in prepared:
        merged["id"] = str(uuid.uuid4())
        docs.append(provenance.stamp_create(merged, now))

    try:
        batch = db.batch()
        for doc in docs:
            batch.set(db.collection(COLLECTION).document(doc["id"]), doc)
        batch.commit()
    except Exception:
        log_unexpected("time entry bulk write failed")
        # ONE atomic batch of fresh ids: its first entry tells for all.
        outcome, _stored = concurrency.settle_failed_create(
            db.collection(COLLECTION).document(docs[0]["id"]))
        if outcome == concurrency.WRITE_UNKNOWN:
            return [], [concurrency.WRITE_OUTCOME_UNCERTAIN_ERROR]
        if outcome == concurrency.WRITE_ABSENT:
            return [], ["Erreur lors de la sauvegarde. Veuillez réessayer."]
    for doc in docs:
        provenance.note_commit(COLLECTION, doc["id"])

    return docs, []


def get_time_entry_strict(entry_id: str) -> Optional[dict]:
    """Fetch a single time entry strictly (propagates read errors).

    Returns ``None`` only when absent, never on transient read failure so write
    callers do not treat an unreadable entry as missing.
    """
    if not is_addressable_id(entry_id):
        return None
    doc = db.collection(COLLECTION).document(entry_id).get()
    if doc.exists:
        return doc.to_dict()
    return None


def get_time_entry(entry_id: str) -> Optional[dict]:
    """Fetch a single time entry by ID (fail-open: ``None`` on a read error)."""
    if not is_addressable_id(entry_id):
        return None
    try:
        return get_time_entry_strict(entry_id)
    except Exception as exc:
        logger.warning("get_time_entry failed for %s: %s", sanitize_log_value(entry_id), exc)
    return None


def list_time_entries(
    dossier_id: Optional[str] = None,
    billable_filter: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
) -> list[dict]:
    """Return time entries, optionally filtered."""
    try:
        query = db.collection(COLLECTION)

        if dossier_id:
            query = query.where(filter=FieldFilter("dossier_id", "==", dossier_id))

        results = [doc.to_dict() for doc in query.stream()]

        # Client-side filters (Firestore single-field index limitation)
        if billable_filter == "billable":
            results = [r for r in results if r.get("billable")]
        elif billable_filter == "non_facture":
            results = [r for r in results if not r.get("invoiced")]

        if date_from:
            results = [r for r in results if r.get("date") and r["date"] >= date_from]
        if date_to:
            results = [r for r in results if r.get("date") and r["date"] <= date_to]

        # Sort by date descending
        results.sort(
            key=lambda e: e.get("date") or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )

        return results
    except Exception:
        return []


def _filtered_query(
    dossier_id: Optional[str],
    billable_filter: Optional[str],
    date_from: Optional[datetime],
    date_to: Optional[datetime],
) -> "firestore.Query":
    """Build the filtered, (date DESC, id DESC)-ordered time entry query.

    Shared by :func:`list_time_entries_page` and :func:`get_filtered_time_totals`
    so both use the same composite index. ``dossier_id + billable_filter`` is
    not indexed server-side and raises here (rather than letting downstream
    swallow ``FAILED_PRECONDITION`` into empty/zero); callers route it through
    :func:`list_time_entries`.
    """
    if dossier_id and billable_filter:
        raise ValueError(
            "combinaison dossier_id + billable_filter non indexée — "
            "passer par list_time_entries (balayage legacy)"
        )
    query = db.collection(COLLECTION)
    if dossier_id:
        query = query.where(filter=FieldFilter("dossier_id", "==", dossier_id))
    if billable_filter == "billable":
        query = query.where(filter=FieldFilter("billable", "==", True))
    elif billable_filter == "non_facture":
        query = query.where(filter=FieldFilter("invoiced", "==", False))
    if date_from:
        query = query.where(filter=FieldFilter("date", ">=", date_from))
    if date_to:
        query = query.where(filter=FieldFilter("date", "<=", date_to))
    return (
        query
        .order_by("date", direction=firestore.Query.DESCENDING)
        .order_by("id", direction=firestore.Query.DESCENDING)
    )


def list_time_entries_page(
    dossier_id: Optional[str] = None,
    billable_filter: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    limit: int = PAGE_SIZE,
    cursor: Optional[str] = None,
    offset: int = 0,
) -> tuple[list[dict], Optional[str]]:
    """Return one page of time entries plus an opaque next-page cursor.

    Firestore-native cursor pagination: ``order_by(date DESC, id DESC)``
    with ``start_after`` — reads ~``limit`` docs per page instead of
    streaming the whole collection (the ``id`` field mirrors the document ID
    and is always set, giving a total order for ties on ``date``).
    ``list_time_entries`` remains the full-scan path for exports, summaries
    and the dossier_id + billable_filter combination.
    """
    # Before the try: a caller naming a position TWICE is a programming
    # error, and swallowing it into ([], None) would render an empty billing
    # list with no explanation anywhere.
    if offset and cursor:
        raise ValueError("cursor et offset s'excluent — chacun nomme une position")
    try:
        query = _filtered_query(dossier_id, billable_filter, date_from, date_to)
        values = decode_cursor(cursor)
        if offset:
            # An ABSOLUTE page read, for a « Fin » / « ±N » leap. Same
            # ordering, so the same index — and Firestore emits ONE query
            # (order_by -> offset -> limit). It bills the skipped documents,
            # which is why `page` is clamped before it ever gets here.
            query = query.offset(offset)
        elif values and len(values) == 2:
            # decode_cursor preserves encode order: [date, id]
            query = query.start_after({"date": values[0], "id": values[1]})
        docs = [d.to_dict() for d in query.limit(limit + 1).stream()]
        next_cursor = None
        if len(docs) > limit:
            docs = docs[:limit]
            last = docs[-1]
            next_cursor = encode_cursor([last.get("date"), last.get("id")])
        return docs, next_cursor
    except Exception as exc:
        # PII-free: log the exception only, never filter values or doc content.
        logger.warning("list_time_entries_page: paginated query failed: %s", exc)
        return [], None


def count_time_entries_page(
    dossier_id: Optional[str] = None,
    billable_filter: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
) -> Optional[int]:
    """Rows in the filtered set, or None when the count could not be read.

    Runs on the same ordered query as the page read so both share one index
    (an unordered range query fails index lookup, and ``order_by`` keeps
    counts consistent with page pagination). Returns ``None``, never ``0``,
    on failure.
    """
    try:
        values = _aggregation_values(
            _filtered_query(dossier_id, billable_filter, date_from, date_to)
            .count(alias="n")
            .get()
        )
        n = values.get("n")
        return int(n) if n is not None else None
    except Exception as exc:
        logger.warning("count_time_entries_page: aggregation failed: %s", exc)
        return None


def get_filtered_time_totals(
    dossier_id: Optional[str] = None,
    billable_filter: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
) -> dict:
    """Return ``{"hours": float, "amount": int}`` over the list-view filters.

    Server-side aggregation (two SUMs in one RunAggregationQuery) replacing
    the legacy "materialize everything, sum in Python" totals on the /temps/
    list. Built on the same ordered query as :func:`list_time_entries_page`,
    but the aggregation needs its own composite index per filter —
    (filter, date DESC, id DESC, amount DESC, hours DESC): the SUM fields
    must trail the index in alphabetical order, directions matching the
    sort. Returns safe zeros on failure — a broken total must never break
    the list view.
    """
    try:
        query = _filtered_query(dossier_id, billable_filter, date_from, date_to)
        agg_query = query.sum("hours", alias="hours").sum("amount", alias="amount")
        values = _aggregation_values(agg_query.get())
        hours = float(values.get("hours", 0) or 0)
        amount = values.get("amount", 0) or 0
        return {"hours": round(hours, 1), "amount": int(round(amount))}
    except Exception as exc:
        logger.warning("get_filtered_time_totals: aggregation failed: %s", exc)
        return {"hours": 0.0, "amount": 0}


def update_time_entry(
    entry_id: str, data: dict, *, expected_etag: Optional[str] = None
) -> tuple[Optional[dict], list[str]]:
    """Update an existing time entry inside a transaction. Returns ``(updated_doc, errors)``.

    Always executes in one transaction (even when ``expected_etag`` is ``None``)
    so a concurrent invoice commit cannot lose its ``invoiced``/``invoice_id``
    flip. Checks ``expected_etag`` and ``invoiced`` on the transactional read,
    ignores :data:`_PROTECTED_ON_UPDATE`, and moves ``dossier_id`` changes via
    :mod:`models.billing_move` inside the same transaction.
    """
    changes = {
        key: value for key, value in _sanitize_data(data).items()
        if key not in _PROTECTED_ON_UPDATE
    }
    ref = db.collection(COLLECTION).document(entry_id)

    @firestore.transactional
    def _apply(transaction) -> dict:
        # The read comes FIRST (the real client refuses a transactional read
        # after a staged write), and every check below reads THIS snapshot —
        # never a copy taken before the transaction began.
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused(["Entrée de temps introuvable."])
        existing = snap.to_dict() or {}
        if not concurrency.matches(existing, expected_etag):
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        if existing.get("invoiced"):
            raise _Refused(["Impossible de modifier une entrée déjà facturée."])

        merged = {**existing, **changes}
        # A CHANGED dossier is a move, and a move follows ONE rule
        # (models/billing_move): the target is re-read in THIS transaction
        # and its labels come from that read — never from the caller's
        # copy, resolved outside any transaction. A blank target is left to
        # _validate (« Un dossier doit être associé… »).
        target = str(merged.get("dossier_id") or "").strip()
        if target and target != str(existing.get("dossier_id") or ""):
            fields = billing_move.target_fields(transaction, ref, target)
            if fields is None:
                raise _Refused([billing_move.TARGET_NOT_FOUND])
            merged.update(fields)
        merged["amount"] = _compute_entry_amount(
            merged.get("hours", 0), merged.get("rate", 0),
            bool(merged.get("billable")),
        )
        phases.apply_sous_phase_default(merged)
        errors = _validate(merged)
        if errors:
            raise _Refused(errors)

        provenance.stamp_update(merged, datetime.now(timezone.utc))
        transaction.set(ref, merged)
        return merged

    try:
        merged = _apply(db.transaction())
    except _Refused as refusal:
        return None, refusal.errors
    except Exception:
        log_unexpected("time entry write failed")
        return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."]
    provenance.note_commit(COLLECTION, entry_id)

    return merged, []


MOVE_INVOICED_ERROR = (
    "Impossible de déplacer une entrée déjà facturée : annulez d'abord la "
    "facture qui la porte — l'annulation libère ses entrées —, puis "
    "déplacez-la. Rien n'a été déplacé."
)


def move_time_entry(
    entry_id: str,
    to_dossier: dict,
    *,
    from_dossier_id: str,
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str], bool]:
    """Move an un-invoiced time entry to another dossier. Returns ``(doc, errors, moved)``.

    Runs all checks in one transaction (missing -> invoiced -> already in
    target -> ``from_dossier_id`` match -> ``expected_etag`` -> target exists
    re-read) and partially updates only :data:`models.billing_move.LABEL_KEYS`
    plus provenance, leaving billing fields and ``phase`` untouched.
    """
    to_id = billing_move.target_id(to_dossier)
    if not to_id:
        return None, [billing_move.TARGET_REQUIRED], False
    if not billing_move.is_addressable(entry_id):
        return None, ["Entrée de temps introuvable."], False
    ref = db.collection(COLLECTION).document(entry_id)

    @firestore.transactional
    def _apply(transaction) -> tuple[dict, bool]:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused(["Entrée de temps introuvable."])
        existing = snap.to_dict() or {}
        if existing.get("invoiced"):
            raise _Refused([MOVE_INVOICED_ERROR])
        stored = str(existing.get("dossier_id") or "")
        if stored == to_id:
            return existing, False
        if stored != str(from_dossier_id or "").strip():
            raise _Refused([billing_move.from_mismatch_error(existing)])
        if not concurrency.matches(existing, expected_etag):
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        fields = billing_move.target_fields(transaction, ref, to_id)
        if fields is None:
            raise _Refused([billing_move.TARGET_NOT_FOUND])
        written = {**fields, **provenance.update_fields(datetime.now(timezone.utc))}
        transaction.update(ref, written)
        return {**existing, **written}, True

    try:
        doc, moved = _apply(db.transaction())
    except _Refused as refusal:
        return None, refusal.errors, False
    except Exception:
        log_unexpected("time entry move failed")
        return None, ["Erreur lors du déplacement. Veuillez réessayer."], False
    if moved:
        provenance.note_commit(COLLECTION, entry_id)
    return doc, [], moved


def get_time_entries_bulk(entry_ids: list[str]) -> dict[str, dict]:
    """Fetch many time entries in ONE round-trip. Returns {id: doc}.

    Mirrors ``models.dossier.get_dossiers_bulk`` / ``partie.get_parties_bulk``
    — document-ID lookups need no index. **Unlike those two, this one fails
    CLOSED**: it propagates. Its caller is the bulk phase reclassification, a
    WRITE path, and a read failure degraded to ``{}`` there would report every
    single item « introuvable » — a batch of fabricated refusals the caller
    would take at face value. Same reasoning as ``folder.subtree_members``
    (fails closed) against ``folder.list_documents`` (fails open): a list on a
    screen may degrade, a write's view of the world may not.
    """
    unique_ids = [e for e in dict.fromkeys(entry_ids) if e]
    if not unique_ids:
        return {}
    refs = [db.collection(COLLECTION).document(eid) for eid in unique_ids]
    return {
        snap.id: snap.to_dict() for snap in db.get_all(refs) if snap.exists
    }


def set_time_entry_phase(
    entry_id: str, phase: str, sous_phase: str,
    *, expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str], bool]:
    """Reclassify a time entry's litigation phase — INVOICED OR NOT.

    The ONE writer allowed past the ``invoiced`` wall, and the reason it is
    allowed is that the wall protects the invoice's MONEY figures and the
    phase is not one of them: ``phase``/``sous_phase`` appear on no invoice,
    no ``lineitems`` record, no gabarit placeholder and no DAV serializer —
    they feed the budget's ``aggregate_actuals`` and the list badges, and
    nothing else. ``invoiced`` is therefore never consulted here.

    What keeps that claim true is the WRITE SHAPE, not a promise: a partial
    ``update()`` of the phase pair plus the write's own stamp
    (``provenance.update_fields`` — updated_at, etag, updated_via, and
    mcp_updated_at when the connector writes), never the merged
    full-document ``set()`` that :func:`update_time_entry` performs. The
    function is structurally incapable of moving hours, rate, amount or
    description, and a test pins the key set. Never "simplify" this into ``update_time_entry``
    with a relaxed guard — that guard's refusal is what makes the connector's
    ``update_time_entry`` output schema (« invoiced: always false ») true.

    Validation is ``phases.validate_pair`` ALONE, deliberately not the
    module's ``_validate``: a legacy row with a blank description or zero
    hours must stay reclassifiable, and none of those fields is written.

    Returns ``(doc, errors, changed)``. The third member deviates from the
    house ``(doc, errors)`` convention on purpose (the
    ``folder.delete_folder`` precedent): the bulk caller must report
    « applied » apart from « already carried that code », and deriving that
    in each caller is how two callers drift. An unchanged pair writes
    NOTHING — no updated_at churn, no etag churn — which is what makes a
    reclassification pass replayable (the ``complete_task`` doctrine).

    ``expected_etag`` (keyword-only): a CHANGED pair commits only if the
    stored etag is still that one (``models.concurrency``, same partial
    write, same key set); a stale one returns ``[STALE_ETAG_ERROR]`` and
    writes nothing. An UNCHANGED pair is answered before the comparison,
    whatever etag is given: there is no update to lose when the row already
    carries the requested code, and refusing a no-op would break the
    replayability above. ``None`` is the unchanged single ``update()``.
    """
    existing = get_time_entry(entry_id)
    if not existing:
        return None, ["Entrée de temps introuvable."], False

    resolved, sous = phases.resolve_pair(phase, sous_phase)
    pair = {"phase": resolved, "sous_phase": sous}
    # Validate FIRST: an unknown sub-code leaves the parent underived, and
    # reporting that as « phase requise » would send the caller to fix the
    # wrong half.
    errors = phases.validate_pair(pair)
    if errors:
        return None, errors, False
    if not pair["phase"]:
        # Reclassifying means ASSIGNING a code. « Hors phase » (HOR) is the
        # vocabulary's own answer for unclassifiable work — blanking is a
        # regression this path deliberately cannot perform.
        return None, ["Une phase du litige est requise."], False

    if (existing.get("phase", ""), existing.get("sous_phase", "")) == (
        pair["phase"], pair["sous_phase"]
    ):
        return existing, [], False

    if not concurrency.matches(existing, expected_etag):
        return None, [concurrency.STALE_ETAG_ERROR], False

    now = datetime.now(timezone.utc)
    stamp = provenance.update_fields(now)
    try:
        concurrency.commit_fields(
            db.collection(COLLECTION).document(entry_id),
            {
                "phase": pair["phase"],
                "sous_phase": pair["sous_phase"],
                **stamp,
            },
            expected_etag=expected_etag,
            read_etag=concurrency.etag_of(existing),
        )
    except concurrency.StaleWrite:
        return None, [concurrency.STALE_ETAG_ERROR], False
    except concurrency.Vanished:
        return None, ["Entrée de temps introuvable."], False
    except Exception:
        log_unexpected("time entry phase write failed")
        return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."], False
    provenance.note_commit(COLLECTION, entry_id)

    return {**existing, **pair, **stamp}, [], True


# Returned when transactional read finds entry absent (distinguished from failed read).
TIME_ENTRY_NOT_FOUND = "Entrée de temps introuvable."


def delete_time_entry(entry_id: str) -> tuple[bool, str]:
    """Delete a time entry inside a transaction. Returns ``(success, error_message)``.

    Reads, checks ``invoiced``, and deletes atomically so a concurrent invoice
    commit cannot cite a deleted source.
    """
    ref = db.collection(COLLECTION).document(entry_id)

    @firestore.transactional
    def _apply(transaction) -> None:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused([TIME_ENTRY_NOT_FOUND])
        if (snap.to_dict() or {}).get("invoiced"):
            raise _Refused(["Impossible de supprimer une entrée déjà facturée."])
        transaction.delete(ref)

    try:
        _apply(db.transaction())
    except _Refused as refusal:
        return False, refusal.errors[0]
    except Exception:
        log_unexpected("time entry delete failed")
        return False, "Erreur lors de la suppression. Veuillez réessayer."
    return True, ""


# Summary & batch operations


# Shared implementation lives in models/__init__.py; aliased so this module's
# helpers (and their tests) keep a stable local name.
_aggregation_values = aggregation_values


def get_unbilled_totals_strict() -> dict:
    """Return unbilled billable totals across all dossiers via aggregation.

    STRICT: propagates Firestore / index errors rather than masking them as
    zero (used by the dashboard's fail-closed « Travail non facturé » tile).
    Uses the ``timeentries`` composite index
    ``(billable ASC, invoiced ASC, amount ASC, hours ASC)``.
    """
    query = (
        db.collection(COLLECTION)
        .where(filter=FieldFilter("billable", "==", True))
        .where(filter=FieldFilter("invoiced", "==", False))
    )
    agg_query = query.sum("hours", alias="hours").sum("amount", alias="amount")
    values = _aggregation_values(agg_query.get())
    hours = float(values.get("hours", 0) or 0)
    amount = values.get("amount", 0) or 0
    return {"hours": round(hours, 1), "amount": int(round(amount))}


def get_unbilled_totals() -> dict:
    """Fail-open counterpart of :func:`get_unbilled_totals_strict` (display/MCP)."""
    try:
        return get_unbilled_totals_strict()
    except Exception as exc:
        logger.warning("get_unbilled_totals: aggregation query failed: %s", exc)
        return {"hours": 0.0, "amount": 0}


def get_time_summary(dossier_id: str, entries: Optional[list[dict]] = None) -> dict:
    """Return totals for a dossier: total_hours, total_billable_amount, unbilled_hours, unbilled_amount."""
    if entries is None:
        entries = list_time_entries(dossier_id=dossier_id)
    total_hours = 0.0
    total_billable_amount = 0
    unbilled_hours = 0.0
    unbilled_amount = 0

    for e in entries:
        h = e.get("hours", 0)
        amt = e.get("amount", 0)
        total_hours += h
        if e.get("billable"):
            total_billable_amount += amt
        if not e.get("invoiced") and e.get("billable"):
            unbilled_hours += h
            unbilled_amount += amt

    return {
        "total_hours": round(total_hours, 1),
        "total_billable_amount": total_billable_amount,
        "unbilled_hours": round(unbilled_hours, 1),
        "unbilled_amount": unbilled_amount,
    }


def get_unbilled_time_entries(dossier_id: str) -> list[dict]:
    """Return time entries not yet invoiced for a dossier."""
    entries = list_time_entries(dossier_id=dossier_id)
    return [e for e in entries if e.get("billable") and not e.get("invoiced")]


def list_time_entries_strict(dossier_id: str) -> list[dict]:
    """All time entries of *dossier_id*, unordered — propagates read errors.

    Used by write and alert callers (invoicing selection, budget consumption)
    where silent fallback to ``[]`` would omit billable time or suppress alerts.
    Single-field equality uses Firestore's automatic index.
    """
    if not dossier_id:
        return []
    query = db.collection(COLLECTION).where(
        filter=FieldFilter("dossier_id", "==", dossier_id)
    )
    return [doc.to_dict() or {} for doc in query.stream()]


def list_all_strict(transaction) -> list[dict]:
    """Strict capped reader over all time entries inside *transaction* (``models/full_reads``)."""
    return full_reads.stream_all(db.collection(COLLECTION), transaction=transaction)


def get_unbilled_time_entries_strict(dossier_id: str) -> list[dict]:
    """:func:`get_unbilled_time_entries`'s selection — the same predicate —
    over :func:`list_time_entries_strict`: a read error PROPAGATES."""
    return [e for e in list_time_entries_strict(dossier_id)
            if e.get("billable") and not e.get("invoiced")]


def mark_time_entries_invoiced(entry_ids: list[str], invoice_id: str) -> list[str]:
    """Update time entries as invoiced. Returns the IDs that failed to update.

    Note: invoice creation no longer uses this helper — it flips sources
    inside its own transaction. Kept for callers needing a standalone flip.
    """
    now = datetime.now(timezone.utc)
    failed_ids: list[str] = []
    for eid in entry_ids:
        try:
            db.collection(COLLECTION).document(eid).update({
                "invoiced": True,
                "invoice_id": invoice_id,
                **provenance.update_fields(now),
            })
        except Exception as exc:
            logger.warning(
                "mark_time_entries_invoiced failed for %s: %s",
                sanitize_log_value(eid), exc,
            )
            failed_ids.append(eid)
    return failed_ids
