"""The MCP tool handlers — the reads, plus the writes of mcp.tools.WRITE_TOOLS.

Each handler takes the validated ``arguments`` dict and returns a
JSON-serializable payload; the endpoint wraps it in the MCP envelope.
Handlers call EXISTING model/util functions only. Nothing here may assume a
Flask request context.

**Read handlers must never write to Firestore.** Only the handlers named in
:data:`mcp.tools.WRITE_TOOLS` mutate anything. Their families — and the
counts — live in ONE place, :data:`mcp.disclosure.FAMILIES` (which
``WRITE_TOOLS`` is derived from); the promises the connector makes about
what it can NEVER do live beside them in :data:`mcp.disclosure.NEVERS`, each
backed by a sweep of this module's syntax tree (tests/test_mcp_disclosure).
Restating either here is how they drifted before. The writable collections
are ``notes`` (with their write-once ``revisions`` subcollection, lot 1b),
``tasks``, ``hearings``, ``protocols`` (with their ``steps`` subcollection,
lot 1b), ``timeentries``, ``expenses`` (since lot 3b also MOVED to another
dossier while un-invoiced — ``models/billing_move``), ``parties``,
``invoices`` (with its ``lineitems`` subcollection, and the ``invoiced``
flips import_invoice and — since lot 3b — create_invoice cause on the two
billing collections, which a void releases), ``documents`` (since lot 2A T7
its filing fields — display name, date, tags, folder and a PRESUMED
category set outside any analysis —, plus its ``analyse`` cache, the
DERIVED ``category`` and an append-only ``analyses`` journal entry; and
since lot 2A T8 NEW documents — a filled gabarit, a Markdown text printed
on the active note template, a copy within its own dossier — with their
bytes in Storage, written through ``services/gabarits`` and
``models/document`` (a new object, create-only); never an existing
document's file, never ``notes_internes``; since lot 2A T9 an uploaded
file, filed as a NEW document under the id its ticket reserved; since lot
3b an invoice's note d'honoraires, through ``services/note_honoraires``),
``folders`` (lot 2A T7: created, renamed, moved — never a system folder;
T8: « Projets » created on first use by a generation; since 2026-09-30 the
default tree of a dossier ``create_dossier`` creates, and « Factures »
under « Mandat » for an invoice note), ``doc_templates``
(lot 2A T9 through the upload ticket, T10 from a stored document —
``create_template``/``update_template``: a template created, its metadata
corrected, or a NEW version of its file with its write-once ``versions``
entry — never its « actif » designation; lot 2B: ``create_template`` given
``substitutions`` stores a TEMPLATIZED copy of the stored document, whose
own record and object are only read), ``mcp_upload_tickets`` (the
ticket's own record) and
``dossiers`` (since lot 4b also its STATUS — through
``services/dossier_dav.run_status_transition``, which tombstones or
un-tombstones the dossier's DAV members in ``dav_sync`` exactly as the web
form's save does — one party link's roles or lawyer, its DETACHMENT and
the party-name snapshots). Since lot 4b ``parties`` gains its
``mandataires`` entries (added, corrected, detached — one at a time) and
an identity or conflict check INSCRIBED as presumed
(``update_kyc_status(source="mcp")`` — never confirmed here), and a
detached link is journaled in ``audit_events`` by the MODEL that
commits it (``dossier_party`` / ``mandataire`` — no handler calls
``record_deletion``). Storage is written only by those creators — and, for the
upload ticket, by ``models/upload_ticket``, which holds every Storage verb
on its staging object (the session opened for the sandbox's PUT; the
object consumed once the ticket settles). ``begin_upload``'s ``upload_url``
is the ONE capability URL any output carries (plan D4 — never stored:
its persist hook strips it from ``mcp_idempotency``). ONE path reaches
outside the practice's own stores:
``decide_rendez_vous``'s refusal, through ``services/rendez_vous``, cancels
the Outlook meeting of a pending Bookings request (Graph ``/cancel``, with
the service's fixed text) — and a « never » of the registry forbids any
other. (An edited event's copy in the lawyer's own Outlook calendar follows
through the Outlook mirror cron — every 10 minutes during office hours —
never through this code.)

The versioned-drafts family (``save_draft``/``revise_draft``/``get_draft``/
``list_drafts``) LEFT this connector on 2026-09-02 with the internal chat
client it was built for: the practice moved to a Claude for Work account
under a data-processing agreement, so the reason the chat existed — keeping
privileged material out of a consumer product — no longer holds. Nothing
was ever stored in ``chat_drafts``; the feature never saw use.
**NOTHING is ever deleted** — a detached party or mandataire is a LINK
leaving an array, the contact staying, and a reopened dossier's DAV
tombstones are sync bookkeeping, not records —, no handler writes a
payment itself and no invoice is ever marked « payée » by a status change
(``mcp.disclosure.NEVERS`` — the sweep would catch a handler reaching a
payment writer). Since lot 5b a payment exists only as a REGISTER entry
(under ``athena:write`` since 2026-10-05, when the lawyer removed the
separate ``athena:comptabilite`` grant): an administration
encaissement or a trust fee payment, whose model writes the invoice's
payment in the entry's own transaction (which may turn the invoice payée)
— the ACCOUNTING handlers reach it through ``services/comptabilite``
alone, and no other handler reaches a register writer (derived:
``tests/test_mcp_accounting.py``). Since lot 3b (BILL) an invoice IS created from real
unbilled sources — consuming the year's next number, allocated inside the
model's transaction —, corrected while a brouillon, promoted (envoyée,
en_retard) and voided, and a budget version is appended: the ``budgets``
collection and the two ``counters`` (``invoices-{year}``,
``budget-{dossier_id}``) are written, through their models only. And a
READ handler writes nothing at all — that is why, for example,
``list_protocol_steps`` derives overdue status by date comparison instead
of calling ``check_overdue_steps``, which writes. (Note the request path itself does
write outside the tool path: ``bearer.stamp_token_last_used``,
``oauth.touch_client``, and ``mcp/write_support.py``'s idempotency
records.)

**Every note write MUST bump the dossier's CTag, and every contact write
the addressbook's.** ``models/note.py`` and ``models/partie.py`` never bump
— bumping lives in the caller (``routes/notes.py``, ``routes/parties.py``,
``dav/dossier_collections.py``). A tool path that writes and skips
``bump_ctag(f"dossier:{dossier_id}")`` — or, for a contact, the address
book's one door ``services/carnet.apres_ecriture_contact`` (it also keeps a
supplier off the phone) — leaves the record visible in the web UI while
DavX5 silently never re-syncs it: nothing errors, and only the phone is
wrong.

**A dossier write must resolve every party id BEFORE the model sees it.**
``dossier._rebuild_party_mirrors`` subscripts ``c["id"]`` raw, so an entry
without an id raises an uncaught ``KeyError`` — an HTTP 500, not a
validation error — and ``_validate`` never checks for the key.

**Guards run in the HANDLER, ahead of the model.** An invoiced entry, a
missing name, an unknown id are refused here, in French, before any model
function is reached. That started as a `dry_run` obligation — a preview
that skipped them announced successes the live call refused — and the
preview is gone since 2026-08-27, but the guards stay: refusing early with
a message that names the field beats refusing late with a model error.

Serialization rules (§10.1):
* money → ``<field>_cents`` (int) + ``<field>_display`` (fr-CA string);
* date-only fields stored at midnight UTC (timeentries/expenses ``date``,
  invoice ``date``/``due_date``, task ``due_date``, protocol
  ``start_date``/``end_date``/step ``deadline_date``, dossier
  ``opened_date``/``closed_date``/``prescription_date``) → the UTC
  calendar date as YYYY-MM-DD via :func:`mcp.tools.date_str` — NEVER
  through ``to_mtl``;
* true timestamps → ISO 8601 in America/Montreal via
  :func:`mcp.tools.iso_mtl`.
"""

import base64
import binascii
import dataclasses
import functools
import hashlib
import hmac
import io
import re
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Callable, Optional

from google.api_core.exceptions import NotFound

from config import Config
from dav.sync import (
    ACTIVE_DOSSIER_STATUSES,
    bump_ctag,
    collection_for,
    record_tombstone,
    relocation_plan,
    remove_tombstone,
)
from mcp import coverage, import_audit
from mcp.write_support import (
    NO_REPLAY_KEY, register_persistence_hooks, run_write,
)
from pagination import decode_cursor, encode_cursor
from models import audit_event as audit_event_model
from models import budget as budget_model
from models import concurrency
from models import dav_ids
from models import doc_template as doc_template_model
from models import dossier as dossier_model
from models import document as document_model
from models import expense as expense_model
from models import financial_statements as fs_model
from models import folder as folder_model
from models import hearing as hearing_model
from models import invoice as invoice_model
from models import note as note_model
from models import partie as partie_model
from models import protocol as protocol_model
from models import reference
from models import task as task_model
from models import time_entry as time_entry_model
from models import transcription_reunion as tr_model
from models import trust as trust_model
from models import upload_ticket as upload_ticket_model
from security import TAG_RE, sanitize
from services import carnet
from services import comptabilite as comptabilite_service
from services import courrier as courrier_service
from services import docx_identifiers as identifiers_service
from services import dossier_dav as dossier_dav_service
from services import financial_statements as statements_service
from services import gabarit_champs as gabarit_service
from services import gabarits as gabarit_writer
from services import note_honoraires as note_honoraires_service
# The receipt's dossier copy after a connector attach, and the copy status a
# receipt read reports (2026-11-10: the lawyer opened receipts to Claude).
from services import pieces_justificatives as pieces_service
from services import protocoles as protocol_service
from services import rendez_vous as rendez_vous_service
from services import template_names
from services import transcription_reunion as transcription_reunion_service
from tz import MTL, mtl_to_utc
from utils import (
    analyse_blocs, budget_math, civilite, contact_roles, cron_schedule, deadlines,
    docx_templatize, email_text, graph_courrier, kyc, msg_text, pdf_text, periods,
    phases, receipt_image, recurrence, storage_identity, taxonomie,
)
from utils.cabinet import cabinet_dict
from utils.docx_fill import _CONTROL_RE, extract_placeholders, validate_template
from utils.docx_leak_scan import (
    LeakScanError,
    fold_key,
    scan_identifiers,
    scrub_core_properties,
    text_residues,
    words_within,
)
from utils.format_fr import format_date_fr, format_rate_fr
from utils.logging_setup import (
    log_courrier_event, log_dossier_event, log_hearing_series_event,
    log_partie_event, log_unexpected,
)
from utils.recours import PRESCRIPTION_LABELS, compute_class
from utils.taxonomie import DOMAINE_LABELS
from utils.template_fields import (
    EMPTY_OPTION_VALUE,
    classify_placeholders,
    is_flow_field,
    is_uppercase_name,
    selected_address,
)
from utils.note_docx import (
    RICH_FIELD,
    assemble_note_print_values,
    build_note_context,
)
from utils.validators import format_phone_display

from mcp.tools import (
    ACCOUNTING_WRITE_TOOLS,
    ADMIN_LEDGER_WINDOW_DAYS,
    ANALYSE_OPERATIONS_MAX,
    BUDGET_HISTORY_MAX,
    BUDGET_NOTE_MAX_CHARS,
    CONCURRENCY_OPTIONAL,
    CONTENT_MAX_CHARS,
    CONCURRENCY_REQUIRED,
    COUNTERPARTY_MAX_CHARS,
    DOCUMENT_MOVE_MAX,
    DOCUMENT_TAGS_MAX,
    DOCUMENT_TITLE_MAX_CHARS,
    DOCUMENT_TEXT_MAX_CHARS,
    ENTRY_BULK_MAX,
    FOLDER_TREE_MAX,
    IMAGE_RESULT_KEY,
    INVOICE_NOTES_MAX_CHARS,
    INVOICE_SOURCES_MAX,
    MARKDOWN_DOCUMENT_MAX_CHARS,
    PHASE_BULK_MAX,
    REGISTER_CLEAR_MAX,
    REGISTER_DESCRIPTION_MAX_CHARS,
    REGISTER_REFERENCE_MAX_CHARS,
    REVERSAL_REASON_MAX_CHARS,
    STATEMENT_POINT_REFS_MAX,
    TOOLS,
    ImageAttachment,
    ToolArgumentError,
    date_str,
    format_cents,
    iso_mtl,
    loggable_id,
)

# Bounded superset size for Python-side post-filtering (§10.1): never more
# than 200 docs fetched per tool call, never a new composite index.
_FETCH_CAP = 200
# Sort floor for rows whose date is missing — they order LAST, never first.
_UTC_MIN = datetime.min.replace(tzinfo=timezone.utc)
_NOTE_PREVIEW_CHARS = 280
_UNBILLED_ROW_CAP = 50
# ── Shared serialization helpers ────────────────────────────────────────

def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


#: The model's error for a stored amount that cannot be read as integer
#: cents, its message the FIELD NAME alone (2026-11-12): one class for
#: every reader, balance_of's included — models.invoice.UnreadableAmount.
UnreadableAmount = invoice_model.UnreadableAmount


def _cents(key: str, cents: Any) -> int:
    """*cents* as integer cents — an absent, None or empty one as 0 — or
    :class:`UnreadableAmount` naming *key*, never the value."""
    try:
        return int(cents or 0)
    except (TypeError, ValueError, OverflowError):
        pass
    # Outside the except block: no __context__ carries int()'s error.
    raise UnreadableAmount(key)


def _money(payload: dict, key: str, cents: Any) -> None:
    value = _cents(key, cents)
    payload[f"{key}_cents"] = value
    payload[f"{key}_display"] = format_cents(value)


def _parse_iso_date(value: str, name: str) -> date:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        raise ToolArgumentError(f"`{name}` must be a valid date in YYYY-MM-DD format")


def _phone(value: str) -> str:
    if not value:
        return ""
    try:
        return format_phone_display(value)
    except Exception:
        return value


def _limit_arg(args: dict, default: int) -> int:
    return int(args.get("limit", default))


def _filter_updated_since(rows: list[dict], args: dict) -> list[dict]:
    """Keep rows whose updated_at is on/after the caller's cutoff.

    Offered ONLY on the fully-materialized tools (tasks, notes, documents,
    parties) — on the 200-doc windowed tools (dossiers, hearings) a filter
    inside the window would silently miss older rows touched recently, so
    they deliberately do not take the argument. Accepts YYYY-MM-DD (a
    Montréal calendar day) or a full ISO-8601 timestamp; a naive value is
    read as Montréal local time.
    """
    raw = args.get("updated_since")
    if not raw:
        return rows
    try:
        cutoff = datetime.fromisoformat(str(raw).strip())
    except ValueError:
        raise ToolArgumentError(
            "`updated_since` must be YYYY-MM-DD or an ISO-8601 timestamp"
        )
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=MTL)
    cutoff = cutoff.astimezone(timezone.utc)
    return [
        r
        for r in rows
        if (ts := _as_utc(r.get("updated_at"))) is not None and ts >= cutoff
    ]


def _list_payload(items: list, truncated: bool) -> dict:
    return {"items": items, "count": len(items), "truncated": truncated}


def _offset_arg(args: dict) -> int:
    return max(0, int(args.get("offset", 0)))


def _offset_page(rows: list, args: dict, limit: int) -> tuple[list, bool, Optional[int]]:
    """Slice a fully-materialized result by offset (G07).

    Correct ONLY because these tools receive the complete, deterministically
    sorted list before slicing — the windowed tools (dossiers, hearings)
    page by cursor instead. NOT snapshot-stable: the list is re-derived per
    request, so a row completed between two pages shifts the following ones.
    Returns (page, truncated, next_offset — None on the last page).
    """
    offset = _offset_arg(args)
    page = rows[offset:offset + limit]
    truncated = len(rows) > offset + limit
    return page, truncated, (offset + limit) if truncated else None


def _freshen_dossier_labels(rows: list[dict], live: dict[str, dict]) -> list[dict]:
    """Overwrite stale creation-time dossier labels with live values.

    dossier_file_number/dossier_title are snapshots frozen at each row's
    last full write — they survived a renumbering migration and every
    intitulé correction, so the audit saw file numbers that no longer
    exist and one dossier under three different titles (PA-D04). The
    STORED snapshot stays the fallback: *live* fails open to {} on a read
    blip, and a deleted dossier's rows keep the only label they have.
    """
    if not live:
        return rows
    out = []
    for r in rows:
        d = live.get(r.get("dossier_id") or "")
        if d:
            r = {
                **r,
                "dossier_file_number": (
                    d.get("file_number") or r.get("dossier_file_number", "")
                ),
                "dossier_title": d.get("title") or r.get("dossier_title", ""),
            }
        out.append(r)
    return out


def _live_dossiers(*row_lists: list[dict]) -> dict[str, dict]:
    """ONE batched get_all over the distinct dossier ids of every list.

    Document-ID lookups need no index; the read cost is the number of
    DISTINCT dossiers on the page. get_dossiers_bulk fails open to {}.
    """
    ids = sorted({
        r.get("dossier_id")
        for rows in row_lists
        for r in rows
        if r.get("dossier_id")
    })
    if not ids:
        return {}
    return dossier_model.get_dossiers_bulk(ids)


def _phase_pair(doc: dict) -> dict:
    """The Phase O classification, code AND bare label.

    The connector WRITES phase/sous_phase on time entries, expenses and tasks
    and, until this shipped, no row builder read them back: it recorded a
    classification it could not verify. The label comes from
    ``phases.PHASE_LABELS`` / ``SOUS_PHASE_LABELS``, which are bare
    («&nbsp;Contestation&nbsp;») — never ``phases.sous_phase_label``, which
    renders « Libellé [CODE] » and would repeat the code the row already
    carries. An unclassified row reads « Non renseignée », which is the
    vocabulary's own name for that state, not an invention.
    """
    phase = doc.get("phase", "") or ""
    sous_phase = doc.get("sous_phase", "") or ""
    return {
        "phase": phase,
        "sous_phase": sous_phase,
        "phase_label": phases.PHASE_LABELS.get(phase, ""),
        "sous_phase_label": phases.SOUS_PHASE_LABELS.get(sous_phase, ""),
    }


def _stamps(doc: dict) -> dict:
    """The stamps every row carries: when, and — since 2026-09-25 — by
    which path, plus the concurrency token.

    created_at/updated_at (PA-G05) are stored on every entity (Architecture
    Rule 7) — the gap was emission-only. True instants → iso_mtl, nullable
    for pre-Rule-7 legacy docs. Note updated_at is NOISY: DAV round-trips,
    protocol-step syncs and bulk folder moves all re-stamp it without
    content changing.

    etag is the stored concurrency token ('' on a legacy doc that never had
    one). created_via/updated_via/mcp_updated_at are what the models stamp
    (models/provenance.py): '' / null on a document not written since
    provenance existed — never a guess."""
    return {
        "created_at": iso_mtl(_as_utc(doc.get("created_at"))),
        "updated_at": iso_mtl(_as_utc(doc.get("updated_at"))),
        "etag": str(doc.get("etag") or ""),
        "created_via": str(doc.get("created_via") or ""),
        "updated_via": str(doc.get("updated_via") or ""),
        "mcp_updated_at": iso_mtl(_as_utc(doc.get("mcp_updated_at"))),
    }


def _reminder_minutes(h: dict) -> Optional[int]:
    """The stored reminder as an integer, ``None`` when unusable.

    The web form and the connector store one of VALID_REMINDER_MINUTES, but
    a phone VALARM may carry any duration (``vevent_to_hearing``), and a
    legacy document may lack the key — in which case the VEVENT serializer
    applies 1440, which is therefore what the phone shows."""
    value = h.get("reminder_minutes", 1440)
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _hearing_row(h: dict, *, pending: bool = False) -> dict:
    """One calendar event. *pending* (the bookings "pending" mode of
    list_hearings, lot 1b L7) adds the requester and the contact a
    confirmation would link — never on an ordinary agenda row."""
    all_day = bool(h.get("all_day"))
    start = _as_utc(h.get("start_datetime"))
    end = _as_utc(h.get("end_datetime"))
    modalite = h.get("modalite", "présentiel")
    row = {
        "id": h.get("id", ""),
        "title": h.get("title", ""),
        "hearing_type": h.get("hearing_type", ""),
        # Forum is derived from the type (never stored) — expose it so a
        # client need not carry the type→forum table.
        "forum": hearing_model.forum_of(h.get("hearing_type", "")),
        "start": date_str(start) if all_day else iso_mtl(start),
        "end": date_str(end) if all_day else iso_mtl(end),
        "all_day": all_day,
        "location": h.get("location", ""),
        "modalite": modalite,
        "modalite_label": hearing_model.MODALITE_LABELS.get(modalite, modalite),
        "conference_uri": h.get("conference_uri", ""),
        "court": h.get("court", ""),
        "judge": h.get("judge", ""),
        "status": h.get("status", ""),
        "notes": h.get("notes", ""),
        "dossier_id": h.get("dossier_id", "") or "",
        "dossier_file_number": h.get("dossier_file_number", ""),
        "dossier_title": h.get("dossier_title", ""),
        "reminder_minutes": _reminder_minutes(h),
        "serie_id": str(h.get("serie_id") or ""),
        "source": str(h.get("source") or ""),
        **_stamps(h),
    }
    if pending:
        row["confirmation"] = str(h.get("confirmation") or "")
        row["client_nom"] = str(h.get("client_nom") or "")
        row["client_email"] = str(h.get("client_email") or "")
        row["partie_suggeree_id"] = str(h.get("_partie_id") or "")
        row["partie_suggeree_nom"] = str(h.get("_partie_nom") or "")
    return row


def _task_row(t: dict, *, today: Optional[date] = None) -> dict:
    # A closed task is never overdue, whatever its due date says, and an
    # undated one cannot be late. `today` is threaded from the handler so
    # every row of one response shares a single clock read.
    status = t.get("status", "")
    is_overdue = status not in ("terminée", "annulée") and deadlines.is_past_due(
        t.get("due_date"), today=today or deadlines.today_mtl()
    )
    return {
        "id": t.get("id", ""),
        "title": t.get("title", ""),
        "description": t.get("description", ""),
        "priority": t.get("priority", ""),
        "status": status,
        "category": t.get("category", ""),
        "due_date": date_str(t.get("due_date")),
        "is_overdue": is_overdue,
        "completed_date": iso_mtl(_as_utc(t.get("completed_date"))),
        "dossier_id": t.get("dossier_id") or None,
        "dossier_file_number": t.get("dossier_file_number", ""),
        "dossier_title": t.get("dossier_title", ""),
        "related_note_id": t.get("related_note_id"),
        **_phase_pair(t),
        **_stamps(t),
    }


def derive_step_status(stored: str, deadline, *, today: date) -> str:
    """The step status a fresh read of the deadline implies.

    The STORED status is a fossil: ``check_overdue_steps`` is its only writer
    of ``en_retard``, it has no branch that ever CLEARS one, and it runs only
    when a browser loads the protocol page. A step stamped by the pre-2026-07-30
    wall-clock rule (which fired at 00:00 UTC — 20:00 the previous evening in
    Montréal) therefore carries ``en_retard`` for ever, and no read handler may
    repair it (writing from a read path is forbidden and pinned by a test).

    So the connector derives instead. ``complété`` is authoritative and never
    re-derived — completion is a fact, not a computation. Everything else
    follows the deadline against the Montréal calendar day.
    """
    if stored == "complété":
        return "complété"
    if deadlines.is_past_due(deadline, today=today):
        return "en_retard"
    if stored == "en_cours":
        return "en_cours"
    return "à_venir"


def _step_row(
    s: dict,
    today: date,
    *,
    dossier: Optional[dict] = None,
) -> dict:
    deadline = _as_utc(s.get("deadline_date"))
    stored = s.get("status", "")
    status = derive_step_status(stored, deadline, today=today)
    # Consistent BY CONSTRUCTION: both come from the same predicate, so the
    # « status: en_retard + is_overdue: false » pair the audit found can no
    # longer be emitted.
    is_overdue = status == "en_retard"
    badge = protocol_model.resolve_step_actor_badge(s, dossier)
    return {
        "id": s.get("id", ""),
        "order": s.get("order", 0),
        "title": s.get("title", ""),
        "description": s.get("description", ""),
        "cpc_reference": s.get("cpc_reference", ""),
        "deadline_date": date_str(deadline),
        "status": status,
        "status_stored": stored,
        "status_differs": status != stored,
        "mandatory": bool(s.get("mandatory")),
        "deadline_locked": bool(s.get("deadline_locked")),
        # The template offset the deadline was computed from (days after
        # the protocol's start date) — a step that has one follows a new
        # start date; null on a custom step, which never moves by itself.
        "deadline_offset_days": s.get("deadline_offset_days"),
        "date_confirmed": bool(s.get("date_confirmed")),
        "completed_date": iso_mtl(_as_utc(s.get("completed_date"))),
        "linked_task_id": s.get("linked_task_id"),
        "linked_hearing_id": s.get("linked_hearing_id"),
        "notes": s.get("notes", ""),
        "is_overdue": is_overdue,
        "actor": str(s.get("actor") or ""),
        "actor_label": (badge or {}).get("label", ""),
        "key_milestone": str(s.get("key_milestone") or ""),
        # Lot 1b (L6): the phase the step carries — the defaults a new
        # time entry or task on the dossier is offered — read back, since
        # update_protocol_step and add_protocol_step now write it.
        **_phase_pair(s),
        **_stamps(s),
    }


def _dossier_row(d: dict) -> dict:
    # WP13: the list-level status fixes the interrompue-vs-échue blindness
    # (a past prescription_date used to be indistinguishable from a blown
    # deadline without one get_dossier call per row).
    derived = dossier_model.derive_prescription(d)
    return {
        "id": d.get("id", ""),
        "file_number": d.get("file_number", ""),
        "title": d.get("title", ""),
        "status": d.get("status", ""),
        "domaine": d.get("domaine", ""),
        "domaine_label": DOMAINE_LABELS.get(d.get("domaine", ""), ""),
        "role": d.get("role", ""),
        "tribunal": d.get("tribunal", ""),
        "court_file_number": d.get("court_file_number", ""),
        "opened_date": date_str(_as_utc(d.get("opened_date"))),
        "prescription_date": date_str(_as_utc(d.get("prescription_date"))),
        "prescription_status": derived["status"],
        "prescription_date_effective": date_str(
            _as_utc(derived["date_effective"])
        ),
        "clients": [c.get("name", "") for c in d.get("clients", [])],
        "opposing_parties": [p.get("name", "") for p in d.get("opposing_parties", [])],
        **_stamps(d),
    }


#: What a read refused over an unreadable amount says it could not do — and
#: that it answers nothing rather than a row without its balance.
_UNREADABLE_READ = (
    "son solde et son retard ne peuvent pas être lus, et rien n'est rendu")
#: What ``update_invoice`` refused over one says — before any write.
_UNREADABLE_WRITE = "son solde ne peut pas être lu, et rien n'a été écrit"


def _refuse_unreadable_amount(invoice: dict, consequence: str) -> None:
    """Refuse BY NAME an invoice whose balance the model cannot read
    (``invoice.unreadable_balance_field``, the strictest read of its stored
    amounts): its number and the amount's French name, never the value
    (2026-11-12). Every invoice payload of this module reads both amounts,
    the balance and the lateness; ``int()``'s error quoted the stored value,
    which the endpoint's catch-all logged in its traceback — and, after
    ``update_invoice``'s commit, its answer failed on a write that had
    landed. A read refuses its whole answer, never a row short of its
    balance; ``update_invoice`` refuses before any write."""
    field = invoice_model.unreadable_balance_field(invoice)
    if field is None:
        return
    number = str(invoice.get("invoice_number") or invoice.get("id") or "")
    raise ToolArgumentError(
        invoice_model.unreadable_amount_message(field, consequence,
                                                number=number),
        reason="invoice_refused")


def _invoice_balance(invoice: dict) -> int:
    """``invoice.balance_of``, or :class:`UnreadableAmount` naming the field
    it cannot read — never ``int()``'s error, which quotes the value. The
    callers refuse an unreadable invoice by name first
    (:func:`_refuse_unreadable_amount`, or the model's own refusal before a
    commit); this keeps a traceback field-only if one ever slips through."""
    field = invoice_model.unreadable_balance_field(invoice)
    if field is not None:
        raise UnreadableAmount(field)
    return invoice_model.balance_of(invoice)


def _invoice_row(inv: dict, *, today: date) -> dict:
    """One invoice line. SHARED with get_billing_snapshot.outstanding_invoices
    — one row shape must not drift between the register and the snapshot, so
    every key added here appears in both.

    The dossier/client labels are the SNAPSHOT taken at issuance, deliberately
    not freshened: an invoice is an accounting artifact, and it must read as
    what was actually sent to the client, not as the file's current title.

    ``is_overdue`` / ``days_overdue`` (2026-11-11) are the MODEL's lateness
    (``invoice.is_overdue``) on *today*, the caller's one Montréal day
    (``deadlines.today_mtl``) — never a comparison of the raw due date here.

    An invoice whose balance the model cannot read is REFUSED by name
    (2026-11-12): the read answers nothing, rather than a raw failure whose
    traceback quoted the stored value.

    ``written_off`` (lot 3a) is what stands written off the invoice
    (« radiation », taxes included — ``invoice.written_off_of``), the third
    term of ``balance``; a malformed array of write-offs is one more thing
    the refusal above names (``write_offs``).
    """
    _refuse_unreadable_amount(inv, _UNREADABLE_READ)
    row = {
        "id": inv.get("id", ""),
        "invoice_number": inv.get("invoice_number", ""),
        "dossier_id": inv.get("dossier_id", ""),
        "dossier_file_number": inv.get("dossier_file_number", ""),
        "client_name": inv.get("client_name", ""),
        "date": date_str(_as_utc(inv.get("date"))),
        "due_date": date_str(_as_utc(inv.get("due_date"))),
        "status": inv.get("status", ""),
        "status_label": invoice_model.STATUS_LABELS.get(
            inv.get("status", ""), inv.get("status", "")
        ),
        "paid_date": date_str(_as_utc(inv.get("paid_date"))),
        # « recorded » only once the accounting module posted an amount
        # (since 2026-08-17 it is the single writer). A balance
        # equal to the total must never be read as « nothing was paid » when
        # it means « nothing was RECORDED » — the distinction the payment
        # field was added to make sayable.
        "payment_basis": "recorded" if int(inv.get("amount_paid", 0)) else "none",
        "is_overdue": invoice_model.is_overdue(inv, today=today),
        "days_overdue": invoice_model.days_overdue(inv, today=today),
    }
    _money(row, "total", inv.get("total", 0))
    _money(row, "amount_due", inv.get("amount_due", 0))
    _money(row, "amount_paid", inv.get("amount_paid", 0))
    _money(row, "written_off", invoice_model.written_off_of(inv))
    _money(row, "balance", _invoice_balance(inv))
    return row


def _prescription_row(d: dict, today: date) -> dict:
    # WP13: the countdown runs on the EFFECTIVE date (a reconnaissance or
    # suspension event may have pushed it later); the raw prescription_date
    # stays emitted beside it as provenance. list_prescription_alerts
    # attaches the derived pair; a row reaching this builder without them
    # (unit tests, direct calls) falls back to the raw date.
    effective = _as_utc(
        d.get("prescription_date_effective") or d.get("prescription_date")
    )
    days_remaining: Optional[int] = None
    last_action: Optional[str] = None
    # last_action_day is INCLUSIVE (on-or-before): when the deadline already
    # falls on a juridical day, last_action_date EQUALS the deadline and
    # differs is False. The web dashboard only shows the date in the differs
    # case; the MCP emits both plus the boolean so a client can do the same
    # instead of reading the duplicate as a data bug (PA-D02).
    last_action_differs = False
    if effective:
        # Countdown against the user's (Montréal) calendar date — UTC
        # "today" runs ahead of the user's evening by up to 5 hours. Floored
        # at 0: an already-blown deadline reads 0, and prescription_status
        # carries the distinction.
        # CIVIL calendar for the countdown (a prescription date, art. 2879
        # C.c.Q.); last_action_day is PROCEDURAL on purpose — the last day
        # the demande can be FILED (art. 2892 C.c.Q., art. 82 C.p.c.).
        days_remaining = max(
            0,
            deadlines.days_until(
                effective, today=today, regime=deadlines.CIVIL
            ) or 0,
        )
        last_day, last_action_differs = deadlines.last_action_day(
            effective.date()
        )
        last_action = last_day.isoformat()
    return {
        "dossier_id": d.get("id", ""),
        "file_number": d.get("file_number", ""),
        "title": d.get("title", ""),
        "prescription_date": date_str(_as_utc(d.get("prescription_date"))),
        "prescription_date_effective": date_str(effective),
        "prescription_status": d.get("prescription_status", ""),
        "days_remaining": days_remaining,
        "last_action_date": last_action,
        "last_action_differs": last_action_differs,
        "droit_action_date": date_str(_as_utc(d.get("droit_action_date"))),
        "prescription_notes": d.get("prescription_notes", ""),
    }


# ── 1. get_agenda ───────────────────────────────────────────────────────

def get_agenda(args: dict) -> dict:
    days_ahead = int(args.get("days_ahead", 14))
    now = datetime.now(timezone.utc)
    cutoff = now + timedelta(days=days_ahead)
    # ONE clock read per request: every derived flag below shares it, so a
    # response can never straddle two calendar days.
    today = deadlines.today_mtl()

    # The window covers whole CIVIL days, `from` through `to`. It opened at
    # the instant `now` first (a 09:00 hearing vanished at 09:01), then at
    # midnight Montréal — after the midnight-UTC start of every all-day
    # hearing of the day, so the 07:00 briefing never listed TODAY's. The
    # read now starts at the earlier of the day's two instants
    # (hearing_model.civil_day_floor) and each row is judged by its civil
    # day (occurrence_day: the UTC date for an all-day hearing, the Montréal
    # date for a timed one) — which also drops the previous evening's timed
    # hearings the widened read brings back, and an all-day hearing of the
    # day after `to`.
    #
    # The LAST day is whole too (finitions, sync-5). The read used to stop
    # at the instant `cutoff`, so the payload reported `to` = that day while
    # dropping every timed hearing of it later than the current time of day
    # (the 07:00 briefing lost a 09:30 hearing on `to`). It stops at
    # civil_day_ceiling(window_to) — midnight Montréal after it, the month
    # view's bound — and the occurrence_day filter keeps the rest honest.
    # Tasks and steps carry DATE-ONLY deadlines (midnight UTC): bounded by
    # the instant `cutoff`, the evening band (20:00-24:00 Montréal, already
    # the next UTC day) let in a deadline of window_to + 1. They are bounded
    # by the LAST instant of window_to's UTC calendar day — the day their
    # rows report (date_str) —, so the three lists agree with the window the
    # payload reports. Not its midnight: a task a jtx client gave a TIME
    # (vtodo_to_task keeps a DATE-TIME DUE as is) is due later that same
    # day, and a bound at midnight dropped it from the day it is listed
    # under (review of the finitions).
    window_to = cutoff.astimezone(MTL).date()
    raw_hearings = [
        h
        for h in hearing_model.on_or_after_day(
            hearing_model.list_hearings_in_range(
                hearing_model.civil_day_floor(today),
                hearing_model.civil_day_ceiling(window_to),
                limit=100,
            ),
            today,
        )
        if h.get("status") != "annulée"
        and (hearing_model.occurrence_day(h) or today) <= window_to
    ]
    deadline_bound = (
        datetime.combine(window_to + timedelta(days=1), datetime.min.time(),
                         tzinfo=timezone.utc)
        - timedelta(microseconds=1)
    )
    raw_tasks = task_model.list_urgent_tasks(deadline_bound, limit=50)
    raw_steps = protocol_model.list_urgent_steps(deadline_bound, limit=50)

    # PA-D04: one batched join over every distinct dossier on the page so
    # the briefing never cites a renumbered file or an inverted intitulé.
    # Steps join through their parent protocol's dossier id.
    live = _live_dossiers(
        raw_hearings, raw_tasks,
        [{"dossier_id": s.get("_dossier_id", "")} for s in raw_steps],
    )

    hearings = [
        _hearing_row(h) for h in _freshen_dossier_labels(raw_hearings, live)
    ]
    urgent_tasks = [
        _task_row(t, today=today)
        for t in _freshen_dossier_labels(raw_tasks, live)
    ]
    urgent_steps = [
        {
            **_step_row(s, today, dossier=live.get(s.get("_dossier_id") or "")),
            "protocol_id": s.get("_protocol_id", ""),
            "protocol_title": s.get("_protocol_title", ""),
            # The id, not just the number. A caller acting on a step — the
            # briefing minting a follow-up task — needs the dossier_id every
            # OTHER agenda row already carries (_hearing_row, _task_row,
            # _prescription_row); without it a file NUMBER is all it has, and
            # create_task refuses a number where it wants a UUID. It is in
            # hand three lines below for the label join, so emitting it costs
            # nothing and removes a per-candidate get_dossier call.
            "dossier_id": s.get("_dossier_id", ""),
            # The protocol doc's own snapshot is DOUBLY stale (copied from
            # the dossier at protocol creation) — prefer the live label.
            "dossier_file_number": (
                (live.get(s.get("_dossier_id") or "") or {}).get("file_number")
                or s.get("_dossier_file_number", "")
            ),
        }
        for s in raw_steps
    ]
    alerts = [
        _prescription_row(d, today)
        for d in dossier_model.list_prescription_alerts(
            now + timedelta(days=60), limit=50
        )
    ]

    unbilled = time_entry_model.get_unbilled_totals()
    stats: dict[str, Any] = {
        "open_dossiers": dossier_model.count_open(),
        "unbilled_hours": unbilled.get("hours", 0.0),
    }
    _money(stats, "unbilled", unbilled.get("amount", 0))
    # Same PA-G09 gap as the billing snapshot, fixed in the same commit —
    # two contradictory firm-wide unbilled figures would be worse than one.
    _money(
        stats,
        "unbilled_expenses",
        expense_model.get_filtered_expense_totals(
            billable_filter="non_facture"
        ).get("amount", 0),
    )
    _money(stats, "outstanding", invoice_model.get_outstanding_total())

    return {
        "window": {
            "from": today.isoformat(),
            "to": window_to.isoformat(),
            "days_ahead": days_ahead,
        },
        "hearings": hearings,
        "urgent_tasks": urgent_tasks,
        "urgent_protocol_steps": urgent_steps,
        "prescription_alerts": alerts,
        "stats": stats,
    }


# ── 2. list_dossiers ────────────────────────────────────────────────────

def list_dossiers(args: dict) -> dict:
    status = args.get("status")
    query = (args.get("query") or "").strip().lower()
    limit = _limit_arg(args, 20)

    # G07: the model cursor was already in hand and thrown away. The
    # request's `cursor` resumes the server scan; the emitted next_cursor
    # is minted from the LAST ROW WE RETURN, so nothing between `limit` and
    # the 200-doc fetch window is ever skipped — a continuation re-scans
    # (over-fetches, never loses) the remainder of the window.
    rows, window_cursor = dossier_model.list_dossiers_page(
        status_filter=status, limit=_FETCH_CAP, cursor=args.get("cursor")
    )
    if query:
        # The sommaire is where the SUBSTANCE lives (« litige successoral »,
        # party circumstances…) — matching only labels made every
        # subject-matter search fail (§7 Q6 of the MCP audit).
        rows = [
            d
            for d in rows
            if query
            in " ".join(
                [
                    d.get("file_number", ""),
                    d.get("title", ""),
                    d.get("court_file_number", ""),
                    d.get("sommaire", ""),
                ]
            ).lower()
        ]
    page = rows[:limit]
    next_cursor: Optional[str] = None
    if len(rows) > limit or window_cursor:
        last = page[-1] if page else None
        if last and last.get("opened_date") and last.get("id"):
            next_cursor = encode_cursor(
                [last.get("opened_date"), last.get("id")]
            )
        else:
            next_cursor = window_cursor
    payload = _list_payload([_dossier_row(d) for d in page],
                            next_cursor is not None)
    payload["next_cursor"] = next_cursor
    return payload


# ── 3. get_dossier ──────────────────────────────────────────────────────

def get_dossier(args: dict) -> dict:
    dossier_id = args.get("dossier_id")
    file_number = args.get("file_number")
    if bool(dossier_id) == bool(file_number):
        raise ToolArgumentError(
            "Provide exactly one of `dossier_id` or `file_number`"
        )

    if file_number:
        # A keyed query, not a scan of the 200 most recently OPENED dossiers:
        # the oldest files in the base — a historical import's, by
        # construction — sat outside that window and read as « absent ».
        # This branch also fails CLOSED where the dossier_id branch below
        # swallows a read error into found: false. The asymmetry is
        # deliberate: « is there already a dossier numbered X? » is the
        # question asked right before creating one, and a false « no » there
        # mints a duplicate nothing can delete.
        d = dossier_model.get_dossier_by_file_number(file_number)
    else:
        d = dossier_model.get_dossier(dossier_id)

    if d is None:
        return {
            "found": False,
            "dossier_id": dossier_id,
            "file_number": file_number,
        }

    did = d.get("id", "")
    action_obj = taxonomie.get_action(d.get("action", ""))
    record = _dossier_row(d)
    record.update(
        {
            "sommaire": d.get("sommaire", ""),
            "clients": d.get("clients", []),
            "opposing_parties": d.get("opposing_parties", []),
            "greffe_number": d.get("greffe_number", ""),
            "juridiction_number": d.get("juridiction_number", ""),
            "competence": d.get("competence", ""),
            "palais_de_justice": d.get("palais_de_justice", ""),
            "district_judiciaire": d.get("district_judiciaire", ""),
            "is_administrative_tribunal": bool(d.get("is_administrative_tribunal")),
            # Forum: "judiciaire" (a Québec judicial court, file number
            # parsed), "administratif"/"federal" (body named in `tribunal`,
            # file number unparsed), or "prejudiciaire" (nothing filed —
            # court_file_number reads « Préjudiciaire »). Legacy "autre" is
            # migrated on read by the model.
            "forum_type": d.get("forum_type", "judiciaire"),
            "mandate_type": d.get("mandate_type", ""),
            "fee_type": d.get("fee_type", ""),
            "fee_notes": d.get("fee_notes", ""),
            "closed_date": date_str(_as_utc(d.get("closed_date"))),
            # Recours & prescription. prescription_date (= "date pour agir") is
            # already in the base row; these are its source fields. domaine /
            # domaine_label are on the base row too.
            "action": d.get("action", ""),
            "action_label": taxonomie.action_label(d.get("action", "")),
            "action_precision": d.get("action_precision", ""),
            # The taxonomy's own guidance for this action. delai is the
            # SUGGESTED delay verbatim, never a computed one; delai_types
            # lists its legal nature(s) as tokens of the closed § 4
            # vocabulary (PE/PA/D/DR/A/R/N/I/S/V/F), delai_types_label the
            # joined French rendering, a_valider a qualification still to be
            # confirmed at the sources, and avis the structured prior-notice
            # obligations. ref_delai cites the source of the DELAY,
            # ref_fondement the seat of the right of action.
            "delai": action_obj.delai if action_obj else "",
            "delai_types": list(action_obj.delai_types) if action_obj else [],
            "delai_types_label": taxonomie.delai_types_label(
                d.get("action", "")
            ),
            "a_valider": bool(action_obj.a_valider) if action_obj else False,
            "delai_point_depart": action_obj.point_depart if action_obj else "",
            "ref_delai": action_obj.ref_delai if action_obj else "",
            "ref_fondement": action_obj.ref_fondement if action_obj else "",
            "avis": [
                {
                    "libelle": v.libelle,
                    "delai": taxonomie.avis_delai_display(v.delai_key),
                    "sanction": v.sanction,
                    "conditionnel": v.conditionnel,
                }
                for v in (action_obj.avis if action_obj else ())
            ],
            "prescription_type": d.get("prescription_type", ""),
            "prescription_label": PRESCRIPTION_LABELS.get(
                d.get("prescription_type", ""), ""
            ),
            "droit_action_date": date_str(_as_utc(d.get("droit_action_date"))),
            # Confirmed avis préalable date — manual, optional; date-only
            # (midnight UTC), so date_str, never iso_mtl.
            "date_avis": date_str(_as_utc(d.get("date_avis"))),
            # Acte interruptif posé (art. 2892 C.c.Q.). Renseignée, elle
            # retire aussi le dossier des prescription_alerts de get_agenda —
            # sans quoi l'assistant continuerait d'avertir d'un délai qui ne
            # court plus. Date seule : date_str, jamais iso_mtl.
            "prise_action_date": date_str(_as_utc(d.get("prise_action_date"))),
            # WP13: the event register + its derived projection. The RAW
            # prescription_date (base row) is never recomputed — provenance;
            # prescription_status/date_effective already computed by
            # _dossier_row via the one derivation seam.
            "prescription_events": [
                {
                    "id": ev.get("id", ""),
                    "type": ev.get("type", ""),
                    "type_label": dossier_model.PRESCRIPTION_EVENT_LABELS.get(
                        ev.get("type", ""), ev.get("type", "")
                    ),
                    "date": date_str(_as_utc(ev.get("date"))),
                    "end_date": date_str(_as_utc(ev.get("end_date"))),
                    "reference": ev.get("reference", ""),
                    "document_id": ev.get("document_id", ""),
                }
                for ev in (d.get("prescription_events") or [])
                if isinstance(ev, dict)
            ],
            "prescription_notes": d.get("prescription_notes", ""),
            # WP14: service of process, one entry PER PARTY (arts. 145/147
            # delays run per party). superseded_by handles the second-PV
            # case — the OPERATIVE service is the one no sibling
            # supersedes. Réponse-deadline derivation is a later phase.
            "significations": [
                {
                    "id": sig.get("id", ""),
                    "partie_id": sig.get("partie_id", ""),
                    "date": date_str(_as_utc(sig.get("date"))),
                    "mode": sig.get("mode", ""),
                    "mode_label": dossier_model.SIGNIFICATION_MODE_LABELS.get(
                        sig.get("mode", ""), sig.get("mode", "")
                    ),
                    "huissier_id": sig.get("huissier_id", ""),
                    "pv_document_id": sig.get("pv_document_id", ""),
                    "superseded_by": sig.get("superseded_by", ""),
                    "confirmee": bool(sig.get("confirmee")),
                }
                for sig in (d.get("significations") or [])
                if isinstance(sig, dict)
            ],
            # get_dossier bypassed _stamps until 2026-09-25, so the record
            # update_dossier edits carried no etag and no provenance.
            **_stamps(d),
            "conflict_check": d.get("conflict_check", kyc.NON_VERIFIE),
            "conflict_check_presumed": kyc.is_presumed(d, kyc.FIELD_CONFLICT),
            "conflict_check_notes": d.get("conflict_check_notes", ""),
        }
    )
    # The théorie de la cause's id — the handle edit_analyse's etag is read
    # through (get_note). Strict: « unreadable » is never reported absent.
    record["analyse_note_id"], record["analyse_note_state"] = (
        _analyse_note_ref(did)
    )
    _money(record, "hourly_rate", d.get("hourly_rate", 0))
    flat_fee = d.get("flat_fee")
    if flat_fee is None:
        record["flat_fee_cents"] = None
        record["flat_fee_display"] = None
    else:
        _money(record, "flat_fee", flat_fee)

    # Contingency rate: stored in basis points → numeric percent + fr-CA
    # display. None when unset — never coerced to 0.
    percent = d.get("contingency_percent")
    if percent is None:
        record["contingency_percent"] = None
        record["contingency_percent_display"] = None
    else:
        record["contingency_percent"] = int(percent) / 100
        record["contingency_percent_display"] = format_rate_fr(int(percent), 100)

    # Amount in dispute (+ derived class). None when unset — never coerced to 0.
    valeur = d.get("valeur")
    if valeur is None:
        record["valeur_cents"] = None
        record["valeur_display"] = None
        record["valeur_classe"] = None
    else:
        _money(record, "valeur", valeur)
        record["valeur_classe"] = compute_class(valeur)

    time_summary = time_entry_model.get_time_summary(did)
    time_out = {
        "total_hours": time_summary.get("total_hours", 0.0),
        "unbilled_hours": time_summary.get("unbilled_hours", 0.0),
    }
    _money(time_out, "total_billable", time_summary.get("total_billable_amount", 0))
    _money(time_out, "unbilled", time_summary.get("unbilled_amount", 0))

    expense_summary = expense_model.get_expense_summary(did)
    expense_out: dict[str, Any] = {}
    _money(expense_out, "total", expense_summary.get("total_expenses", 0))
    _money(expense_out, "unbilled", expense_summary.get("unbilled_expenses", 0))

    invoice_summary = invoice_model.get_invoice_summary(did)
    invoice_out: dict[str, Any] = {"count": invoice_summary.get("count", 0)}
    _money(invoice_out, "total_invoiced", invoice_summary.get("total_invoiced", 0))
    _money(invoice_out, "total_paid", invoice_summary.get("total_paid", 0))
    _money(
        invoice_out, "total_outstanding", invoice_summary.get("total_outstanding", 0)
    )

    # Both summaries take the Montréal day so their overdue counts agree
    # with the derived rows this connector emits elsewhere. Their DEFAULTS
    # (omitted argument) are the historical rules, which is what keeps the
    # web dashboard byte-identical.
    today = deadlines.today_mtl()
    return {
        "found": True,
        "dossier": record,
        "summaries": {
            "tasks": task_model.get_task_summary(did, today),
            "hearings": hearing_model.get_hearing_summary(did),
            "notes": note_model.get_notes_summary(did),
            "documents": document_model.get_document_summary(did),
            "time": time_out,
            "expenses": expense_out,
            "invoices": invoice_out,
            "protocol": protocol_model.get_protocol_summary(did, today),
        },
    }


# ── 4. list_tasks ───────────────────────────────────────────────────────

def list_tasks(args: dict) -> dict:
    status = args.get("status")
    include_completed = bool(args.get("include_completed", False))
    limit = _limit_arg(args, 25)
    today = deadlines.today_mtl()

    tasks = task_model.list_tasks(
        dossier_id=args.get("dossier_id"), status_filter=status
    )
    if not status and not include_completed:
        tasks = [t for t in tasks if t.get("status") in ("à_faire", "en_cours")]
    tasks = _filter_updated_since(tasks, args)

    page, truncated, next_offset = _offset_page(tasks, args, limit)
    page = _freshen_dossier_labels(page, _live_dossiers(page))
    payload = _list_payload(
        [_task_row(t, today=today) for t in page], truncated
    )
    if next_offset is not None:
        payload["next_offset"] = next_offset
    return payload


# ── 5. list_hearings ────────────────────────────────────────────────────

# The arguments of the DATE-WINDOW mode, which the two selection modes
# (serie_id, bookings) refuse rather than silently ignore — a caller that
# sends both is told which one applies.
_HEARING_WINDOW_ARGS = ("date_from", "date_to", "dossier_id")


def _hearing_key(h: dict) -> tuple:
    """(start, id) — the ascending agenda order every mode pages on."""
    return (_as_utc(h.get("start_datetime")) or _UTC_MIN,
            str(h.get("id") or ""))


def _hearing_selection(args: dict) -> tuple[list[dict], str]:
    """The rows of the serie / bookings modes, and the mode's name.

    Both are STRICT reads: a failure is a refusal, never an empty list —
    « aucune demande en attente » or « cette série est vide » over a
    Firestore outage would be a false statement a caller acts on."""
    if "bookings" in args and "serie_id" in args:
        raise ToolArgumentError(
            "`bookings` et `serie_id` s'excluent : un seul mode par appel."
        )
    for key in _HEARING_WINDOW_ARGS:
        if key in args:
            raise ToolArgumentError(
                f"`{key}` ne s'applique pas avec `bookings` ou `serie_id` : "
                "ces modes rendent la liste entière qu'ils désignent."
            )
    if "bookings" in args:
        if args.get("bookings") != "pending":
            raise ToolArgumentError("`bookings` n'admet que « pending ».")
        try:
            rows = rendez_vous_service.lister_en_attente()
        except rendez_vous_service.LectureImpossible:
            raise ToolArgumentError(rendez_vous_service.LECTURE_IMPOSSIBLE)
        return rows, "bookings_pending"
    serie_id = str(args.get("serie_id") or "").strip()
    if not serie_id:
        # "" is a STORED value (every standalone event): list_series
        # refuses it, and so does this mode.
        raise ToolArgumentError(
            "`serie_id` est vide : prenez-le sur une ligne de list_hearings."
        )
    try:
        rows = hearing_model.list_series(serie_id)
    except Exception:
        raise ToolArgumentError(
            "Lecture de la série impossible — réessayez dans un moment."
        )
    # The MCP read contract: never an unconfirmed Bookings import outside
    # the pending mode (a series never holds one; the rule is kept anyway).
    return [h for h in rows if (h.get("confirmation") or "") == ""], "serie"


def _list_hearings_selected(args: dict, limit: int) -> dict:
    rows, mode = _hearing_selection(args)
    resume = decode_cursor(args.get("cursor"))
    rows = sorted(rows, key=_hearing_key)
    if resume and len(resume) == 2 and isinstance(resume[0], datetime):
        marker = (resume[0], str(resume[1]))
        rows = [h for h in rows if _hearing_key(h) > marker]
    truncated = len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if truncated and page:
        last_start, last_id = _hearing_key(page[-1])
        next_cursor = encode_cursor([last_start, last_id])
    page = _freshen_dossier_labels(page, _live_dossiers(page))
    payload = _list_payload(
        [_hearing_row(h, pending=mode == "bookings_pending") for h in page],
        truncated,
    )
    payload["mode"] = mode
    payload["window"] = {"from": None, "to": None}
    payload["next_cursor"] = next_cursor
    return payload


def list_hearings(args: dict) -> dict:
    limit = _limit_arg(args, 25)
    if "bookings" in args or "serie_id" in args:
        return _list_hearings_selected(args, limit)
    today = datetime.now(MTL).date()
    date_from = (
        _parse_iso_date(args["date_from"], "date_from")
        if args.get("date_from")
        else today
    )
    date_to = (
        _parse_iso_date(args["date_to"], "date_to")
        if args.get("date_to")
        else date_from + timedelta(days=60)
    )
    if date_to < date_from:
        raise ToolArgumentError("`date_to` must be on or after `date_from`")
    if (date_to - date_from).days > 366:
        raise ToolArgumentError("The date span must be at most 366 days")

    # Fetch a widened UTC window, then filter per-hearing: all-day events
    # live at midnight UTC (a UTC calendar date), while timed hearings are
    # true instants the user reads in Montreal time — a 22h00 hearing on
    # date_to is stored past midnight UTC and must not fall off the edge.
    # +30h covers Montreal's worst-case UTC offset (EST, UTC-5).
    start_dt = datetime.combine(date_from, dtime.min, tzinfo=timezone.utc)
    end_dt = datetime.combine(date_to, dtime.min, tzinfo=timezone.utc) + timedelta(
        hours=30
    )

    # Cursor without an index. `hearings` carries ZERO composite indexes, so
    # there is no server-side (start_datetime, id) ordering to resume from.
    # Instead the cursor RAISES THE LOWER BOUND on start_datetime — a range
    # filter on the very field the query already orders by, which the
    # automatic single-field index serves — and the exact position inside
    # that instant's tie group is then resolved in Python. Re-reading one
    # tie group per page is the whole cost.
    resume = decode_cursor(args.get("cursor"))
    resume_key: Optional[tuple] = None
    if resume and len(resume) == 2 and isinstance(resume[0], datetime):
        resume_key = (resume[0], str(resume[1]))
        start_dt = max(start_dt, resume[0])

    rows = hearing_model.list_hearings_in_range(start_dt, end_dt, limit=_FETCH_CAP)
    window_full = len(rows) >= _FETCH_CAP

    def _in_window(h: dict) -> bool:
        start = _as_utc(h.get("start_datetime"))
        if not isinstance(start, datetime):
            return False
        if h.get("all_day"):
            local_date = start.astimezone(timezone.utc).date()
        else:
            local_date = start.astimezone(MTL).date()
        return date_from <= local_date <= date_to

    rows = [h for h in rows if _in_window(h)]

    dossier_id = args.get("dossier_id")
    if dossier_id:
        rows = [h for h in rows if h.get("dossier_id") == dossier_id]

    # Hearings read ASCENDING (the agenda order) — the only ascending cursor
    # in the connector, matching list_hearings_in_range's own order_by.
    def _key(h: dict) -> tuple:
        return (_as_utc(h.get("start_datetime")), str(h.get("id") or ""))

    if resume_key is not None:
        rows = [h for h in rows if _key(h) > resume_key]
    rows.sort(key=_key)

    truncated = window_full or len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if truncated and page:
        last_start, last_id = _key(page[-1])
        if last_start and last_id:
            next_cursor = encode_cursor([last_start, last_id])
    page = _freshen_dossier_labels(page, _live_dossiers(page))
    payload = _list_payload([_hearing_row(h) for h in page], truncated)
    payload["mode"] = "window"
    payload["window"] = {"from": date_from.isoformat(), "to": date_to.isoformat()}
    payload["next_cursor"] = next_cursor
    return payload


def _resolve_scope(args: dict, *, default: str, allowed: tuple) -> str:
    """Resolve and VALIDATE the search scope; refuse every contradiction.

    ``dossier`` is implicit as soon as ``dossier_id`` is present, so the
    common call needs no scope at all and the historical behaviour is the
    default. Every incoherent combination is refused loudly rather than
    resolved by precedence: silently preferring one of two contradictory
    arguments is how a caller ends up believing it searched the whole firm
    when it searched one file (the defect this lot exists to remove).
    """
    scope = args.get("scope")
    dossier_id = (args.get("dossier_id") or "").strip()

    if scope is None:
        scope = "dossier" if dossier_id else default
    if scope not in allowed:
        raise ToolArgumentError(
            f"`scope` must be one of: {', '.join(allowed)}."
        )

    if scope == "cabinet" and dossier_id:
        raise ToolArgumentError(
            "`scope=\"cabinet\"` searches every dossier, so it contradicts "
            "`dossier_id`. Drop one: omit dossier_id to search the firm, or "
            "drop scope to search that one file."
        )
    if scope == "general" and dossier_id:
        raise ToolArgumentError(
            "`scope=\"general\"` means the notes attached to NO dossier, so "
            "it contradicts `dossier_id`. Omit one."
        )
    if scope == "dossier" and not dossier_id:
        raise ToolArgumentError(
            "`dossier_id` is required to search one dossier. To search every "
            "dossier instead, ask for it by name: `scope=\"cabinet\"`."
        )
    if scope == "cabinet" and args.get("folder_id"):
        raise ToolArgumentError(
            "`folder_id` identifies a folder INSIDE one dossier and has no "
            "meaning across the firm. Drop it, or pass a dossier_id."
        )
    # Two paging mechanisms with two different orderings: preferring one in
    # silence would serve a page the caller cannot reason about.
    if args.get("cursor") and args.get("offset"):
        raise ToolArgumentError(
            "Pass `cursor` OR `offset`, never both — they page different "
            "orderings."
        )
    if args.get("cursor") and scope != "cabinet":
        raise ToolArgumentError(
            "`cursor` is only available with `scope=\"cabinet\"`; the other "
            "scopes page with `offset`."
        )
    # The mirror image, and the one that actually bites: cabinet scope pages
    # by cursor, so an `offset` here would be accepted, validated, and then
    # silently dropped — every page identical to the first. A caller keeping
    # its offset habit would walk the firm, see the same rows, and conclude
    # the corpus is that small: the very failure this lot exists to remove.
    # Truthiness, so offset: 0 stays a harmless no-op.
    if args.get("offset") and scope == "cabinet":
        raise ToolArgumentError(
            "`offset` does not page `scope=\"cabinet\"` — follow "
            "`next_cursor` from the response instead."
        )
    if args.get("dossier_status") and scope != "cabinet":
        raise ToolArgumentError(
            "`dossier_status` filters ACROSS dossiers and only applies to "
            "`scope=\"cabinet\"`."
        )
    return scope


def _dossier_status_filter(args: dict) -> Optional[set]:
    """Ids of the dossiers matching `dossier_status`, or None for no filter.

    ONE query — a single-field equality, served by the automatic index, so
    no composite index is introduced. Deliberately NOT the paged variant:
    that reads one page (200) and hands back a cursor, and discarding it
    would silently drop every row filed past the 200th matching dossier
    while `truncated` still read false. The id set is one string per
    dossier; completeness costs nothing worth saving here.

    The set can also come back empty because the READ FAILED — the model
    swallows a Firestore error into ``[]`` — which is why callers publish
    the match count rather than letting a zero-row answer pass for fact.
    """
    wanted = args.get("dossier_status")
    if not wanted:
        return None
    return {
        d.get("id", "")
        for d in dossier_model.list_dossiers(status_filter=wanted)
    }


def _cabinet_page(
    rows: list[dict], args: dict, limit: int, key=None
) -> tuple[list[dict], Optional[str], bool]:
    """Page a cabinet-wide result set by KEYSET on (created_at, id).

    Cabinet scope is a NEW mode, so it gets a sound ordering rather than
    inheriting the model's (pinned first, created_at DESC): `pinned` is a
    one-click toggle, and a mutable component in a cursor key can move a row
    across the page boundary. `created_at` and `id` are never rewritten.

    The other scopes keep the model's ordering and their `offset` paging
    UNCHANGED — the two scheduled jobs read those, and a reordered page is a
    behaviour change however harmless it looks.
    """
    def _default_key(row: dict) -> tuple:
        return (_as_utc(row.get("created_at")) or _UTC_MIN,
                str(row.get("id") or ""))

    _key = key or _default_key
    ordered = sorted(rows, key=_key, reverse=True)
    marker = decode_cursor(args.get("cursor"))
    if marker and len(marker) == 2:
        cut = tuple(marker)
        try:
            ordered = [r for r in ordered if tuple(_key(r)) < cut]
        except TypeError:
            # A foreign cursor (another tool's key types) must degrade to
            # page 1 — the documented contract — never crash and never
            # position the reader somewhere arbitrary.
            pass
    page = ordered[:limit]
    truncated = len(ordered) > limit
    next_cursor = None
    if truncated and page:
        when, ident = _key(page[-1])
        # Mint it even when `when` is the _UTC_MIN floor (a legacy row with
        # no created_at): datetime.min round-trips through the codec, and
        # `id` already orders the undated block, so the resume lands inside
        # it. Refusing to mint here stranded the whole tail behind
        # truncated: true with no handle to reach it.
        if ident:
            next_cursor = encode_cursor([when, ident])
    return page, next_cursor, truncated


# ── 6. list_notes ───────────────────────────────────────────────────────

def list_notes(args: dict) -> dict:
    limit = _limit_arg(args, 20)
    scope = _resolve_scope(
        args, default="general", allowed=("general", "dossier", "cabinet")
    )
    matched_dossiers: Optional[int] = None
    dossier_id = args.get("dossier_id")
    # category + query are pure model passthrough (models/note.py already
    # filters both, Python-side over its fetch — PA-G08); the enum at the
    # schema gate matters, because the model silently NO-OPS on an unknown
    # category value instead of erroring.
    category = args.get("category")
    search = args.get("query")
    # include_analyse=True: the MCP read paths EXPOSE the « Théorie de la
    # cause » note (written only through edit_analyse since lot 1b —
    # append_to_note and update_note refuse it). The model's default would
    # silently hide it from Claude.
    if scope == "dossier":
        notes = note_model.list_notes(
            dossier_id=dossier_id, category=category, search=search,
            include_analyse=True,
        )
    else:
        # The model has no "no dossier" query, so BOTH remaining scopes read
        # the same firm-wide set and differ only in the Python filter after
        # it — « général » keeps the notes attached to nothing, « cabinet »
        # keeps them all. The read cost was already being paid on the
        # général path; cabinet simply stops throwing the rest away.
        notes = note_model.list_notes(
            category=category, search=search, include_analyse=True
        )
        if scope == "general":
            notes = [n for n in notes if not n.get("dossier_id")]
        else:
            keep = _dossier_status_filter(args)
            if keep is not None:
                matched_dossiers = len(keep)
                notes = [n for n in notes if n.get("dossier_id") in keep]
    if args.get("pinned") is not None:
        # A SELECT filter — deliberately not the model's `pinned_first`,
        # which only reorders (the obvious mis-wiring).
        want = bool(args["pinned"])
        notes = [n for n in notes if bool(n.get("pinned")) == want]
    if args.get("date_from") or args.get("date_to"):
        # created_at is a true instant; the argument is a Montréal calendar
        # date — compare in MTL (the list_hearings boundary precedent),
        # never date_str/UTC, or an evening note lands on the wrong day.
        lo = (
            _parse_iso_date(args["date_from"], "date_from")
            if args.get("date_from") else None
        )
        hi = (
            _parse_iso_date(args["date_to"], "date_to")
            if args.get("date_to") else None
        )

        def _in_window(n: dict) -> bool:
            ts = _as_utc(n.get("created_at"))
            if ts is None:
                return False
            d = ts.astimezone(MTL).date()
            return (lo is None or d >= lo) and (hi is None or d <= hi)

        notes = [n for n in notes if _in_window(n)]
    notes = _filter_updated_since(notes, args)

    next_cursor = None
    next_offset = None
    if scope == "cabinet":
        page, next_cursor, truncated = _cabinet_page(notes, args, limit)
    else:
        # Untouched: same ordering, same offset paging the two scheduled
        # jobs already read.
        page, truncated, next_offset = _offset_page(notes, args, limit)

    # PA: the row carried NONE of the three dossier fields, so a note found
    # firm-wide could not be attributed to a file without one get_note call
    # each. Added in EVERY scope (the gap was never scope-specific), and
    # freshened from the live dossier the way get_note already does.
    page = _freshen_dossier_labels(page, _live_dossiers(page))
    items = [
        {
            "id": n.get("id", ""),
            "dossier_id": n.get("dossier_id") or "",
            "dossier_file_number": n.get("dossier_file_number", ""),
            "dossier_title": n.get("dossier_title", ""),
            "title": n.get("title", ""),
            "category": n.get("category", ""),
            "pinned": bool(n.get("pinned")),
            "is_analyse": bool(n.get("is_analyse")),
            **_stamps(n),
            "content_preview": (n.get("content", "") or "")[:_NOTE_PREVIEW_CHARS],
        }
        for n in page
    ]
    payload = _list_payload(items, truncated)
    payload["scope"] = scope
    payload["next_cursor"] = next_cursor
    # How many dossiers the dossier_status filter matched (null when no
    # filter was asked for). Zero rows with zero matched dossiers is a
    # filter that selected nothing — or a swallowed read error; either way
    # the caller can see WHY the answer is empty instead of reading it as
    # « the firm holds no such note ».
    payload["dossier_status_matched"] = matched_dossiers
    if next_offset is not None:
        payload["next_offset"] = next_offset
    return payload


# ── 7. get_note ─────────────────────────────────────────────────────────

def get_note(args: dict) -> dict:
    note = note_model.get_note(args["note_id"])
    if note is None:
        return {"found": False, "note_id": args["note_id"]}
    # PA-D04: freshen the stale creation-time dossier labels (one keyed
    # read; the stored snapshot survives a failed lookup).
    (note,) = _freshen_dossier_labels([note], _live_dossiers([note]))
    return {
        "found": True,
        "note": {
            "id": note.get("id", ""),
            "dossier_id": note.get("dossier_id", ""),
            "dossier_file_number": note.get("dossier_file_number", ""),
            "dossier_title": note.get("dossier_title", ""),
            "title": note.get("title", ""),
            "content": note.get("content", ""),
            "category": note.get("category", ""),
            "pinned": bool(note.get("pinned")),
            "is_analyse": bool(note.get("is_analyse")),
            # The théorie's zones, so an edit_analyse operation can be aimed
            # without re-parsing the Markdown by eye; null for an ordinary
            # note (always emitted — the key is required).
            "structure": (
                _analyse_structure(note.get("content", "") or "", headings=True)
                if note.get("is_analyse") else None
            ),
            **_stamps(note),
        },
    }


@functools.lru_cache(maxsize=1)
def _seed_bodies() -> dict:
    """zone key → the stripped body the seeded théorie carries there.

    Parsed ONCE from ``models/note.ANALYSE_SEED`` — the text the note is
    created with — so « is_seed » compares against the real template,
    never a copy of it."""
    seed = note_model.ANALYSE_SEED
    parsed = analyse_blocs.parse(seed)
    bodies = {analyse_blocs.ENTETE: parsed.entete.body(seed).strip()}
    for zone in parsed.blocs:
        bodies.setdefault(zone.key, zone.body(seed).strip())
    return bodies


def _analyse_structure(content: str, *, headings: bool) -> dict:
    """Where the théorie's zones stand (``utils/analyse_blocs.parse``).

    *headings* only on the READ path (get_note): a write result carries
    letters, sizes and flags, never the note's text — it is stored 24 h
    in mcp_idempotency."""
    parsed = analyse_blocs.parse(content)
    seed = _seed_bodies()

    def _zone(zone) -> dict:
        out: dict[str, Any] = {}
        if headings:
            out["heading"] = zone.heading
        body = zone.body(content)
        out["chars"] = len(body)
        out["is_seed"] = body.strip() == seed.get(zone.key)
        return out

    length = len(content)
    return {
        "ok": parsed.ok,
        "editable": parsed.editable,
        "in_order": parsed.in_order,
        "missing": list(parsed.missing),
        "duplicates": list(parsed.duplicates),
        "entete": _zone(parsed.entete),
        "blocs": [{"bloc": zone.key, **_zone(zone)} for zone in parsed.blocs],
        "interstitial_chars": sum(b - a for a, b in parsed.gaps),
        "content_length": length,
        "max_length": note_model.CONTENT_MAX_LENGTH,
        "remaining_chars": max(0, note_model.CONTENT_MAX_LENGTH - length),
    }


def _analyse_note_ref(dossier_id: str) -> tuple[Optional[str], str]:
    """``(analyse_note_id, state)`` for get_dossier — STRICT lookup.

    Through ``find_analyse_note_strict``, never the fail-open display
    helper: a swallowed read error must read « unreadable », not
    « absent » — a caller told « absent » would call edit_analyse to create
    one, and the model refuses that too, but a report saying the analysis
    does not exist would still be false."""
    try:
        note = note_model.find_analyse_note_strict(dossier_id)
    except note_model.AnalyseDuplicateError:
        return None, "duplicate"
    except note_model.AnalyseLookupError:
        return None, "unreadable"
    if note is None:
        return None, "absent"
    return note.get("id") or None, "present"


# ── 8. list_documents ───────────────────────────────────────────────────

FOLDER_READ_ERROR = (
    "Lecture des dossiers de classement impossible — réessayez dans un "
    "moment."
)


def _folder_walk(folders: list[dict]) -> list[tuple[dict, str]]:
    """``(folder, « Parent / Enfant »)`` depth-first by name, over ONE read.

    Never per-row breadcrumb walks: get_folder_breadcrumb costs one doc
    read per ancestor (≤5), which per row would turn a 25-row listing into
    ~100 reads. The tree is built from the dossier's flat folder list (a
    single dossier_id== query). A folder in a parent cycle (never created
    by the application — move_folder refuses one) is reachable from no root:
    it follows the walk with an empty path rather than vanishing."""
    out: list[tuple[dict, str]] = []
    seen: set[str] = set()

    def _walk(nodes: list[dict], prefix: str) -> None:
        for n in nodes:
            name = n.get("name", "") or ""
            path = f"{prefix} / {name}" if prefix else name
            seen.add(n.get("id"))
            out.append((n, path))
            _walk(n.get("children", []), path)

    _walk(folder_model.build_folder_tree(folders), "")
    out.extend((f, "") for f in folders if f.get("id") and f.get("id") not in seen)
    return out


def _folder_paths(folders: list[dict]) -> dict[str, str]:
    """folder_id → « Parent / Enfant » (see :func:`_folder_walk`)."""
    return {f["id"]: path for f, path in _folder_walk(folders) if path}


def _folder_tree_rows(folders: list[dict], roles: dict[str, str]) -> list[dict]:
    """The dossier's folders as ``include_folders`` returns them — ids,
    names, the stored parent, the resolved path, the SYSTEM role and the
    etag the folder edits will expect. Nothing else: no counts (they would
    cost the documents read the row listing already filtered)."""
    return [
        {
            "id": f.get("id", ""),
            "name": f.get("name", "") or "",
            "parent_folder_id": f.get("parent_folder_id") or None,
            "path": path,
            "system_role": roles.get(f.get("id", ""), ""),
            "etag": str(f.get("etag") or ""),
        }
        for f, path in _folder_walk(folders)
    ]


def _document_folder_role(doc: dict, roles: Optional[dict[str, str]]) -> Optional[str]:
    """The system role of the folder *doc* is filed in: ``""`` at the root
    (known without any read), ``None`` when the folders were not read."""
    folder_id = doc.get("folder_id")
    if not folder_id:
        return ""
    if roles is None:
        return None
    return roles.get(folder_id, "")


def _analyse_apercu(doc: dict) -> dict:
    """L'état d'analyse d'un document, pour une LIGNE de liste.

    Étroit à dessein : de quoi décider s'il reste du travail, pas de quoi
    dispenser d'ouvrir le document. Le résumé, l'extrait et les motifs
    restent hors de l'index — les recopier par ligne ferait d'une liste de
    cinquante documents une charge que le plafond ne tiendrait pas, et
    l'appelant a `get_document_text` pour le fond.

    `analysee` est le prédicat que le modèle lit : « ce document a-t-il
    déjà été qualifié ? ». `category_presumee` porte la mention que
    l'écran affiche, pour que le connecteur ne présente jamais une
    supposition avec l'autorité d'une détermination.
    """
    a = doc.get("analyse") or {}
    sous_nature = str(a.get("sous_nature") or "")
    return {
        "analysee": bool(sous_nature),
        "sous_nature": sous_nature,
        "nature_detectee": str(a.get("nature_detectee") or ""),
        "famille": str(a.get("famille") or ""),
        "niveau_protection": a.get("niveau_protection"),
        "privileges": list(a.get("privileges") or []),
        "analyse_confirmee": bool(a.get("confirme")),
        "divergence_protection": bool(a.get("divergence_protection")),
        # D25 : la catégorie stockée — celle du juriste, qu'une analyse
        # garde — diffère de celle que la sous-nature dérive
        # (`nature_detectee`). Lue sur l'état COURANT, par la même règle que
        # la fiche du document.
        "divergence_categorie": bool(
            document_model.analysis_category_divergence(doc)),
        # « analyse » ou « mcp » = présumée (D15 : une catégorie que Claude
        # a posée reste présumée jusqu'au « Confirmer » du juriste, comme
        # celle d'une analyse) ; absente ou « juriste » = déterminée.
        "category_presumee": _category_source(doc) in ("analyse", "mcp"),
    }


def _category_source(doc: dict) -> str:
    """Who posed the document's category — « juriste » for a legacy
    document (and for any value the model never writes), so the enum of
    the output schema is always honoured."""
    source = str(doc.get("category_source") or "juriste")
    return source if source in ("analyse", "mcp") else "juriste"


def list_documents(args: dict) -> dict:
    limit = _limit_arg(args, 25)
    # Every document belongs to a dossier, so there is no « général » scope
    # here — only one file or the whole firm.
    scope = _resolve_scope(args, default="dossier", allowed=("dossier", "cabinet"))
    # The schema no longer marks dossier_id required (relaxing `required` is
    # additive on the wire), but _resolve_scope above still demands it
    # outside cabinet scope — so an omitted dossier_id stays a loud refusal
    # instead of silently becoming a firm-wide scan. Re-checking it here
    # would be dead code: the scope resolver has already raised.
    dossier_id = (args.get("dossier_id") or "").strip()
    include_folders = bool(args.get("include_folders"))
    if include_folders and scope == "cabinet":
        raise ToolArgumentError(
            "`include_folders` rend l'arborescence d'UN dossier : il n'a pas "
            "de sens à l'échelle du cabinet. Retirez-le, ou passez un "
            "dossier_id."
        )
    if include_folders and dossier_model.get_dossier(dossier_id) is None:
        # A mistyped id has no folder either: answered unresolved, the tree
        # would read « this dossier has no folder » — the one statement
        # include_folders promises never to make without knowing.
        raise ToolArgumentError(
            "`dossier_id` : aucun dossier lisible ne porte cet identifiant — "
            "prenez-le dans list_dossiers (ou réessayez : une lecture a pu "
            "échouer)."
        )

    kwargs: dict[str, Any] = {
        "dossier_id": dossier_id or None,
        "category": args.get("category"),
        "search": args.get("query"),
    }
    folder_id = args.get("folder_id")
    if folder_id:
        # Only pass folder_id when supplied: the model's default sentinel
        # (_UNSET) means "no folder filter", while None means dossier root.
        kwargs["folder_id"] = folder_id
    docs = document_model.list_documents(**kwargs)
    if folder_id and args.get("query"):
        # The model skips the folder filter when a search term is present
        # (search spans all folders) — re-apply it so folder_path stays
        # truthful.
        docs = [d for d in docs if d.get("folder_id") == folder_id]

    if args.get("date_from") or args.get("date_to"):
        # Filter on the document's EFFECTIVE date: its own document_date
        # (date-only midnight UTC) when set, else the upload instant's
        # Montréal calendar date — so legacy docs without the new field
        # stay findable by period.
        lo = (
            _parse_iso_date(args["date_from"], "date_from")
            if args.get("date_from") else None
        )
        hi = (
            _parse_iso_date(args["date_to"], "date_to")
            if args.get("date_to") else None
        )

        def _effective(doc: dict):
            own = _as_utc(doc.get("document_date"))
            if own:
                return own.date()
            ts = _as_utc(doc.get("created_at"))
            return ts.astimezone(MTL).date() if ts else None

        def _in_window(doc: dict) -> bool:
            d = _effective(doc)
            if d is None:
                return False
            return (lo is None or d >= lo) and (hi is None or d <= hi)

        docs = [d for d in docs if _in_window(d)]
    docs = _filter_updated_since(docs, args)
    matched_dossiers: Optional[int] = None
    if scope == "cabinet":
        keep = _dossier_status_filter(args)
        if keep is not None:
            matched_dossiers = len(keep)
            docs = [d for d in docs if d.get("dossier_id") in keep]

    # The dossier's folders: ONE query — resolving them firm-wide would be a
    # query per row, so in cabinet scope folder_path is "" (the key stays
    # required; the description says so) and a filed document's
    # folder_system_role is null (not resolved). The read FAILS CLOSED
    # (list_dossier_folders propagates): with include_folders an outage is
    # refused — never an empty tree — and without it the rows degrade to
    # the old "" paths and a null role, never to « ordinary folder ».
    # (get_folder_tree, the reader this used, fails open to [] and made an
    # unreadable store indistinguishable from a dossier without folders.)
    folders: Optional[list[dict]] = None
    if scope != "cabinet":
        try:
            folders = folder_model.list_dossier_folders(dossier_id)
        except Exception:
            if include_folders:
                raise ToolArgumentError(FOLDER_READ_ERROR)
    paths = _folder_paths(folders) if folders is not None else {}
    roles = folder_model.system_roles(folders) if folders is not None else None
    next_cursor = None
    next_offset = None
    if scope == "cabinet":
        page, next_cursor, truncated = _cabinet_page(docs, args, limit)
    else:
        page, truncated, next_offset = _offset_page(docs, args, limit)
    page = _freshen_dossier_labels(page, _live_dossiers(page))
    items = []
    for doc in page:
        size = int(doc.get("file_size", 0) or 0)
        items.append(
            {
                "id": doc.get("id", ""),
                # Present in EVERY scope: a cabinet hit must be attributable
                # without a second call, and the gap was never scope-specific.
                "dossier_id": doc.get("dossier_id") or "",
                "dossier_file_number": doc.get("dossier_file_number", ""),
                "dossier_title": doc.get("dossier_title", ""),
                "display_name": doc.get("display_name", ""),
                "category": doc.get("category", ""),
                # Who posed the category — the edit tools' D15 « présumée »
                # rule, readable before any edit is attempted.
                "category_source": _category_source(doc),
                # D18: true = the lawyer chose or confirmed it — the one
                # category update_document never replaces.
                "category_set_by_lawyer": document_model.category_set_by_lawyer(doc),
                "file_type": doc.get("file_type", ""),
                "file_size": size,
                "file_size_display": document_model.format_file_size(size),
                "version": doc.get("version", 1),
                "folder_id": doc.get("folder_id"),
                # Resolved per row from the one-query map — "" = dossier
                # root (folder_id null) or a dangling folder reference.
                "folder_path": paths.get(doc.get("folder_id") or "", ""),
                # « projets » / « portail » = a SYSTEM folder (renaming or
                # moving it is refused); "" = ordinary or root; None = not
                # resolved (cabinet scope, or the folders were unreadable).
                "folder_system_role": _document_folder_role(doc, roles),
                "document_date": date_str(_as_utc(doc.get("document_date"))),
                # Les DEUX textes du document. `description` était un
                # troisième champ qui recopiait le résumé; il a été retiré
                # le 2026-08-31. `notes_internes` est le texte du juriste —
                # il paraît ici parce que c'est SON système, et qu'une note
                # « pièce D-4, à coter » est précisément ce qu'un appelant
                # doit voir avant de proposer un classement.
                "resume": str((doc.get("analyse") or {}).get("resume") or ""),
                "notes_internes": doc.get("notes_internes", ""),
                "genere_depuis": doc.get("genere_depuis", ""),
                "tags": doc.get("tags", []),
                # L'état de l'analyse — sans quoi un appelant ne peut pas
                # savoir ce qui a DÉJÀ été qualifié, et refait le travail à
                # chaque reprise (le défaut qui a tué le premier lot réel).
                # Une liste blanche étroite : le résumé, les motifs et
                # l'extrait vivent dans le document, pas dans un index.
                **_analyse_apercu(doc),
                **_stamps(doc),
            }
        )
    payload = _list_payload(items, truncated)
    payload["scope"] = scope
    payload["next_cursor"] = next_cursor
    payload["dossier_status_matched"] = matched_dossiers
    if next_offset is not None:
        payload["next_offset"] = next_offset
    if folder_id:
        crumbs = folder_model.get_folder_breadcrumb(dossier_id, folder_id)
        payload["folder_path"] = " / ".join(c["name"] for c in crumbs)
    if include_folders:
        # `folders` is not None here: an unreadable store was refused above.
        tree = _folder_tree_rows(folders or [], roles or {})
        payload["folders"] = tree[:FOLDER_TREE_MAX]
        payload["folders_truncated"] = len(tree) > FOLDER_TREE_MAX
    return payload


# ── 8b. list_templates ──────────────────────────────────────────────────

# The arguments of each mode — the other mode's are REFUSED, never ignored:
# a kind filter silently dropped on a detail call (or a dossier_id on a
# list) would answer a question the caller did not ask.
_TEMPLATE_LIST_ARGS = ("kind", "category", "query", "offset", "limit")
_TEMPLATE_DETAIL_ARGS = ("dossier_id", "client_id", "adverse_id", "destinataire_id")
# Versions shown in detail mode, newest first (versions_truncated says more).
_TEMPLATE_VERSIONS_SHOWN = 20
TEMPLATE_READ_ERROR = "Lecture des gabarits impossible — réessayez dans un moment."
_SLOT_ENTRIES_FR = {"client_id": "clients", "adverse_id": "parties adverses"}
# The namespaces a SPECIAL kind's own flow fills: utils/note_docx for
# « note » (note.*), utils/invoice_docx for « note_honoraires » (facture.*,
# and the h./d./p. fields of its repeated rows — p. since 2026-11-08, the
# payments) and for « note_credit » (nc.* and a few facture.* fields, lot
# 3d). The gabarit classifier knows none of them and files them under
# passthrough — reported as « blocs to write » they would send a caller
# composing the invoice total by hand. One table since lot 3d, in the field
# catalogue's module (utils/template_fields.FLOW_PREFIXES / is_flow_field),
# which the gabarit page reads too; tests/test_mcp_template_reads.py pins it
# against the builders.
# Each flow runs on BOTH surfaces — the application's button and the
# connector's create_document (lot 2A: source « markdown »; lot 3b: source
# « invoice_note ») — so neither is named alone. The credit note (lot 3d)
# has the application's button alone: no tool generates it.
_FLOW_SOURCES_FR = {
    "note": (
        "une note — « Imprimer (Word) » dans l'application, ou "
        "create_document (source « markdown ») : les champs note.* viennent "
        "de la note ou du texte fourni"
    ),
    "note_honoraires": (
        "la facture — create_document (source « invoice_note »), ou « Note "
        "d'honoraires (Word) » dans l'application : les champs facture.* et "
        "les lignes viennent de la facture, le destinataire de son client"
    ),
    "note_credit": (
        "une radiation de la facture — « Générer la note de crédit », sur la "
        "fiche de la facture dans l'application, et nulle part ailleurs (aucun "
        "outil ne la génère) : les champs nc.* viennent de la radiation, les "
        "champs facture.* de sa facture, le destinataire de son client"
    ),
    "avis_interets": (
        "un avis d'intérêts de la facture — « Générer l'avis d'intérêts », sur "
        "la fiche de la facture dans l'application, et nulle part ailleurs (aucun "
        "outil ne le génère) : les champs ai.* viennent de l'avis d'intérêts, "
        "les champs facture.* de sa facture, le destinataire de son client"
    ),
}
# The party slots each SPECIAL kind's own flow fills — and no other:
# utils/invoice_docx.build_invoice_context passes the invoice's dossier and
# its client as the DESTINATAIRE, with client=None and adverse=None;
# utils/note_docx.build_note_context passes the note's dossier alone. A
# preview on the gabarit resolution (first client by default) would report
# client.* « resolved » where the flow prints « [CHAMP MANQUANT : …] », and
# destinataire.* missing where the invoice fills it. Pinned against both
# builders by tests/test_mcp_template_reads.py. The credit note (lot 3d)
# reads the invoice's dossier and client as the note d'honoraires does.
_FLOW_SLOTS = {
    "note": ("dossier",),
    "note_honoraires": ("dossier", "destinataire"),
    "note_credit": ("dossier", "destinataire"),
    "avis_interets": ("dossier", "destinataire"),
}
_FLOW_ORIGIN_FR = {"note": "la note imprimée", "note_honoraires": "la facture",
                   "note_credit": "la radiation et sa facture",
                   "avis_interets": "l'avis d'intérêts et sa facture"}
_SLOT_ARGS = (("client_id", "client"), ("adverse_id", "adverse"),
              ("destinataire_id", "destinataire"))

# True when the special kind's own flow fills a name (case-insensitive, as
# that flow matches — note_docx lowers its lookups): one rule, the
# catalogue's.
_is_flow_field = is_flow_field


def _template_placeholders(template: dict) -> list[str]:
    """The stored placeholder names, strings only (a hand-edited record
    must not crash the classifier)."""
    return [p for p in (template.get("placeholders") or []) if isinstance(p, str)]


def _template_row(template: dict) -> dict:
    """One gabarit, as both modes show it — see output_schemas
    ``_template_summary``: metadata and counts, NEVER the filename, the
    original filename (a client's name may be in it) or the storage path."""
    names = _template_placeholders(template)
    classification = classify_placeholders(names)
    kind = template.get("kind") or "gabarit"
    flow = [n for n in classification.passthrough if _is_flow_field(n, kind)]
    return {
        "id": template.get("id", ""),
        "name": template.get("name", "") or "",
        "description": template.get("description", "") or "",
        "category": template.get("category") or "autre",
        "kind": kind,
        "version": int(template.get("version") or 1),
        "active": doc_template_model.is_active(template),
        "placeholder_count": len(names),
        "auto_count": len(classification.auto),
        "manual_count": len(classification.manual),
        "bloc_count": len(classification.passthrough) - len(flow),
        "flow_count": len(flow),
        "slots_required": sorted(classification.slots_required),
        "validation_warnings": [
            str(w) for w in (template.get("validation_warnings") or [])
        ],
        **_stamps(template),
    }


def _gabarit_refusal(
    exc: "gabarit_service.GenerationRefused", *, dossier_id: str,
) -> ToolArgumentError:
    """A slot resolution refused by the service, in the CONNECTOR's words.

    The service's messages are the popup's (« rouvrez la fenêtre ») — the
    connector has no window, so it phrases its own from the stable
    ``reason`` and ``field``, naming the tool that gives the right id. Never
    a value: the ids themselves are not echoed either."""
    field, reason = exc.field, exc.reason
    if reason == "dossier_not_found":
        return ToolArgumentError(
            "`dossier_id` : aucun dossier lisible ne porte cet identifiant — "
            "prenez-le dans list_dossiers (ou réessayez : une lecture a pu "
            "échouer)."
        )
    if reason == "slot_foreign" and field == "adverse_id" and not dossier_id:
        return ToolArgumentError(
            "`adverse_id` exige un `dossier_id` : une partie adverse est "
            "celle d'un dossier."
        )
    if reason == "slot_foreign":
        return ToolArgumentError(
            f"`{field}` ne figure pas parmi les "
            f"{_SLOT_ENTRIES_FR.get(field, 'parties')} du dossier — prenez "
            "l'identifiant dans get_dossier."
        )
    if reason == "slot_unknown":
        return ToolArgumentError(
            f"`{field}` : aucun contact lisible ne porte cet identifiant — "
            "prenez-le dans list_parties ou get_dossier."
        )
    if reason == "slot_ambiguous":
        return ToolArgumentError(
            f"`{field}` doit être précisé : le dossier compte plusieurs "
            f"{_SLOT_ENTRIES_FR.get(field, 'parties')} et ce gabarit en lit "
            "un. Prenez l'identifiant dans get_dossier."
        )
    return ToolArgumentError(exc.message)


def _version_row(entry: dict, current: int) -> dict:
    version = entry.get("version")
    version = version if isinstance(version, int) and not isinstance(version, bool) else 0
    restored = entry.get("restored_from")
    return {
        "version": version,
        "current": version == current,
        # A version entry's created_at/_via are its INSTALLATION: write-once
        # records, never edited — named for what they are, so no reader
        # mistakes them for an editable record's stamps.
        "installed_at": iso_mtl(_as_utc(entry.get("created_at"))),
        "installed_via": str(entry.get("created_via") or ""),
        "restored_from": (
            restored if isinstance(restored, int) and not isinstance(restored, bool)
            else None
        ),
        "file_size": int(entry.get("file_size") or 0),
    }


def _manual_field_row(field: "gabarit_service.InventoryField") -> dict:
    options = None
    if field.options:
        options = [
            {"label": label, "value": value,
             "prints_nothing": value == EMPTY_OPTION_VALUE}
            for label, value in field.options
        ]
    return {
        "name": field.name,
        "default": field.default,
        "uppercase": is_uppercase_name(field.name),
        "options": options,
    }


def list_templates(args: dict) -> dict:
    if "template_id" in args:
        return _template_detail(args)
    for key in _TEMPLATE_DETAIL_ARGS:
        if key in args:
            raise ToolArgumentError(
                f"`{key}` ne s'applique qu'avec `template_id` : il résout les "
                "champs d'UN gabarit. Passez template_id, ou retirez-le."
            )
    try:
        rows = doc_template_model.list_templates(
            category=args.get("category"), search=args.get("query"),
            strict=True,
        )
    except doc_template_model.TemplateReadError:
        raise ToolArgumentError(TEMPLATE_READ_ERROR)
    kind = args.get("kind")
    if kind:
        # Legacy records carry no kind and read as ordinary gabarits.
        rows = [t for t in rows if (t.get("kind") or "gabarit") == kind]
    page, truncated, next_offset = _offset_page(rows, args, _limit_arg(args, 20))
    payload = {"mode": "list",
               **_list_payload([_template_row(t) for t in page], truncated)}
    if next_offset is not None:
        payload["next_offset"] = next_offset
    return payload


def _template_detail(args: dict) -> dict:
    for key in _TEMPLATE_LIST_ARGS:
        if key in args:
            raise ToolArgumentError(
                f"`{key}` ne s'applique qu'à la liste : omettez template_id, "
                f"ou retirez `{key}`."
            )
    template_id = str(args.get("template_id") or "").strip()
    if not template_id:
        raise ToolArgumentError(
            "`template_id` est vide : prenez-le sur une ligne de la liste "
            "(list_templates sans template_id)."
        )
    if "/" in template_id:
        # No template id holds a slash (UUIDv4). Handed to the client, one
        # would address a DEEPER document — `{id}/versions/{n}` reads a
        # version entry as if it were a template — or fail as a malformed
        # path, which the strict read would report « réessayez ». Absence.
        return {"mode": "detail", "found": False, "template_id": template_id}
    try:
        template = doc_template_model.get_template(template_id, strict=True)
    except doc_template_model.TemplateReadError:
        raise ToolArgumentError(TEMPLATE_READ_ERROR)
    if template is None:
        return {"mode": "detail", "found": False, "template_id": template_id}
    template = {**template, "placeholders": _template_placeholders(template)}
    kind = template.get("kind") or "gabarit"
    flow_slots = _FLOW_SLOTS.get(kind)
    # A modèle is never filled: nothing to resolve strictly, no slot to
    # name — the preview must never ask for what no fill will use.
    modele = doc_template_model.is_modele(template)
    if flow_slots is not None:
        # A special kind is filled by ITS flow, which never reads some
        # slots: an id for one of them would preview a resolution the
        # application never makes — refused, never ignored.
        for key, slot in _SLOT_ARGS:
            if key in args and slot not in flow_slots:
                raise ToolArgumentError(
                    f"`{key}` ne s'applique pas à ce type de gabarit : "
                    f"l'application le remplit depuis {_FLOW_ORIGIN_FR[kind]}, "
                    f"sans jamais ce créneau. Retirez `{key}`."
                )

    # The SAME resolution a fill makes — strict: a slot that is not on the
    # dossier is refused, never swapped for the first party, and a slot the
    # template reads must be NAMED when the dossier offers several (the
    # preview must promise nothing a fill would then refuse).
    classification = classify_placeholders(template["placeholders"])
    dossier_id = str(args.get("dossier_id") or "").strip()
    try:
        slots = gabarit_service.resolve_slots(
            dossier_id,
            str(args.get("client_id") or ""),
            str(args.get("adverse_id") or ""),
            str(args.get("destinataire_id") or ""),
            required_slots=(
                classification.slots_required
                if flow_slots is None and not modele else ()),
            refuse_ambiguous=flow_slots is None and not modele,
        )
    except gabarit_service.GenerationRefused as exc:
        raise _gabarit_refusal(exc, dossier_id=dossier_id)
    if flow_slots is not None:
        # resolve_slots defaults an omitted client/adverse slot to the
        # dossier's first entry; the special flows fill NEITHER, and pass no
        # party documents to the role blocks — mirror them exactly, so each
        # flag says what the application would print.
        slots = dataclasses.replace(
            slots, client=None, client_id="", adverse=None, adverse_id="",
            parties={},
        )
    resolved = gabarit_service.resolve_auto_values(template, slots)
    # Flags only — the resolved VALUES stay here (SPEC H.4 D5): an address
    # or an email has no business in the model's context for this question.
    inventory = gabarit_service.field_inventory(template, slots, resolved=resolved)

    auto_fields = [
        {"name": f.name, "resolved": f.resolved, "slot": f.slot or None}
        for f in inventory.fields if f.kind == "auto"
    ]
    warnings: list[str] = []
    current = int(template.get("version") or 1)
    try:
        entries = doc_template_model.list_versions(
            template_id, limit=_TEMPLATE_VERSIONS_SHOWN + 1, strict=True)
        versions: Optional[list[dict]] = [
            _version_row(e, current) for e in entries[:_TEMPLATE_VERSIONS_SHOWN]
        ]
        versions_truncated = len(entries) > _TEMPLATE_VERSIONS_SHOWN
    except doc_template_model.TemplateReadError:
        versions, versions_truncated = None, False
        warnings.append(
            "L'historique des versions n'a pas pu être lu (versions : null) "
            "— le reste de la réponse est complet."
        )

    if kind in doc_template_model.SPECIAL_KINDS:
        warnings.append(
            f"Ce gabarit se remplit depuis {_FLOW_SOURCES_FR[kind]} (voir "
            "flow_fields) — jamais à la main."
        )
        name = doc_template_model.ACTIVE_KIND_NAMES.get(kind, kind)
        if doc_template_model.is_active(template):
            warnings.append(
                f"Gabarit ACTIF des « {name} » : c'est celui que "
                "l'application et create_document remplissent. Seul le "
                "juriste change cette désignation, dans l'application."
            )
        else:
            warnings.append(
                f"Ce gabarit n'est PAS le gabarit actif des « {name} » : ni "
                "l'application ni create_document ne s'en servent tant que "
                "le juriste ne l'a pas désigné."
            )
    if modele:
        warnings.append(_MODELE_NEVER_FILLED)
        if template["placeholders"]:
            warnings.append(_MODELE_FIELDS_NEVER_FILLED)
    read_slots = set() if modele else set(classification.slots_required)
    usable = read_slots if flow_slots is None else read_slots & set(flow_slots)
    never = sorted(read_slots - usable)
    if never:
        warnings.append(
            "Ce type de gabarit ne remplit jamais le(s) créneau(x) "
            f"{', '.join(never)} : leurs champs s'imprimeront « [CHAMP "
            "MANQUANT : …] » dans l'application — à retirer du gabarit."
        )
    if usable & {"dossier", "client", "adverse"} and slots.dossier is None:
        warnings.append(
            "Aucun dossier fourni : les champs du dossier et des parties sont "
            "rapportés non résolus. Passez dossier_id pour les résoudre."
        )
    if "destinataire" in usable and not slots.destinataire_id:
        # A special flow that reads the destinataire — the note d'honoraires
        # and the credit note (lot 3d) — takes it from the invoice's client.
        warnings.append(
            "Les champs destinataire.* viennent du client de la facture (à "
            "défaut, de son adresse de facturation) : passez destinataire_id "
            "= ce client pour les voir résolus."
            if flow_slots is not None else
            "Ce gabarit lit le créneau « destinataire » et aucun n'est "
            "retenu : ses champs s'imprimeraient « [CHAMP MANQUANT : …] »."
        )
    if template.get("validation_warnings") and not modele:
        warnings.append(
            "Des champs sont fragmentés par Word (voir validation_warnings) : "
            "ils ne se rempliront pas tant qu'ils n'auront pas été retapés "
            "dans Word."
        )

    dossier = slots.dossier
    return {
        "mode": "detail",
        "found": True,
        "template": {
            **_template_row(template),
            "active_designated_at": (
                iso_mtl(_as_utc(template.get("active_designated_at")))
                if doc_template_model.is_active(template) else None
            ),
        },
        "dossier": (
            {"id": dossier.get("id", "") or slots.dossier_id,
             "file_number": dossier.get("file_number", "") or "",
             "title": dossier.get("title", "") or ""}
            if dossier else None
        ),
        "slots": {
            "client_id": slots.client_id or None,
            "adverse_id": slots.adverse_id or None,
            "destinataire_id": slots.destinataire_id or None,
        },
        "auto_fields": auto_fields,
        "unresolved_auto_fields": [f["name"] for f in auto_fields if not f["resolved"]],
        "manual_fields": [
            _manual_field_row(f) for f in inventory.fields if f.kind == "manual"
        ],
        "blocs": [
            {"name": f.name, "uppercase": is_uppercase_name(f.name)}
            for f in inventory.fields
            if f.kind == "passthrough" and not _is_flow_field(f.name, kind)
        ],
        "flow_fields": [
            f.name for f in inventory.fields
            if f.kind == "passthrough" and _is_flow_field(f.name, kind)
        ],
        "versions": versions,
        "versions_truncated": versions_truncated,
        "warnings": warnings,
    }


# ── 9. list_parties ─────────────────────────────────────────────────────

def list_parties(args: dict) -> dict:
    limit = _limit_arg(args, 20)
    parties = partie_model.list_parties(
        type_filter=args.get("type"),
        role_filter=args.get("contact_role"),
        search=args.get("query"),
    )
    parties = _filter_updated_since(parties, args)
    page, truncated, next_offset = _offset_page(parties, args, limit)
    items = [
        {
            "id": p.get("id", ""),
            "display_name": partie_model.display_name(p),
            "type": p.get("type", ""),
            "contact_role": p.get("contact_role", ""),
            "is_organization": p.get("type") == "organization",
            # The SELECTED address block, not address_city: an organization's
            # address lives in work_address_* (the form hides the personal
            # block for a company), so reading the personal city reported
            # every organization as city-less.
            "city": selected_address(p).get("city", ""),
            **_stamps(p),
        }
        for p in page
    ]
    payload = _list_payload(items, truncated)
    if next_offset is not None:
        payload["next_offset"] = next_offset
    return payload


# ── 10. get_partie ──────────────────────────────────────────────────────

def _addr_str(value: Any) -> str:
    """Coerce a stored address component to the string the schema declares.

    The CardDAV PUT path can store a LIST here: vobject parses an ADR
    component with an unescaped comma (a well-known bug in non-DavX5
    clients — RFC 6350 requires ``\\,``) as a Python list, and
    ``models/partie`` sanitizes only str values, so the list is committed
    silently. Without this coercion, every later ``get_partie`` for that
    contact would emit an array where the declared outputSchema promises a
    string — a strict client would reject the contact forever, with
    nothing anywhere saying why.
    """
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return value or ""


def _address_block(p: dict, prefix: str) -> dict:
    return {
        "street": _addr_str(p.get(f"{prefix}_street", "")),
        "unit": _addr_str(p.get(f"{prefix}_unit", "")),
        "city": _addr_str(p.get(f"{prefix}_city", "")),
        "province": _addr_str(p.get(f"{prefix}_province", "")),
        "postal_code": _addr_str(p.get(f"{prefix}_postal_code", "")),
        "country": _addr_str(p.get(f"{prefix}_country", "")),
    }


def get_partie(args: dict) -> dict:
    partie_id = args["partie_id"]
    p = partie_model.get_partie(partie_id)
    if p is None:
        return {"found": False, "partie_id": partie_id}

    dossier_refs = []
    for d in dossier_model.list_dossiers_for_partie(partie_id):
        # Three ways a contact can be referenced by a dossier since July
        # 2026: as a client, as an opposing party, or as a PARTY'S LAWYER
        # (avocat_ids mirror). Order matters: a lawyer who is also a party
        # reports the party relation.
        if partie_id in d.get("client_ids", []):
            relation = "client"
        elif partie_id in d.get("opposing_party_ids", []):
            relation = "partie_adverse"
        else:
            relation = "avocat"
        dossier_refs.append(
            {
                "id": d.get("id", ""),
                "file_number": d.get("file_number", ""),
                "title": d.get("title", ""),
                "status": d.get("status", ""),
                "relation": relation,
            }
        )

    card = {
        "id": p.get("id", ""),
        "type": p.get("type", ""),
        "contact_role": p.get("contact_role", ""),
        "display_name": partie_model.display_name(p),
        # A component a phone sent multi-valued is stored as a list on a
        # legacy record: the card's contract is a string.
        "prefix": civilite.as_text(p.get("prefix", "")),
        "first_name": civilite.as_text(p.get("first_name", "")),
        "middle_name": civilite.as_text(p.get("middle_name", "")),
        "last_name": civilite.as_text(p.get("last_name", "")),
        "suffix": civilite.as_text(p.get("suffix", "")),
        "organization_name": p.get("organization_name", ""),
        "trade_name": p.get("trade_name", ""),
        "governing_law": p.get("governing_law", ""),
        "language": p.get("language", ""),
        "gender": p.get("gender", ""),
        "pronouns": p.get("pronouns", ""),
        "occupation": p.get("occupation", ""),
        # A « Fonction » the migration has not folded yet reads folded.
        "job_title": partie_model.fold_job_role(
            civilite.as_text(p.get("job_title", "")),
            civilite.as_text(p.get("job_role", ""))),
        "organization": p.get("organization", ""),
        "email": p.get("email", ""),
        "email_work": p.get("email_work", ""),
        "phone_home": p.get("phone_home", ""),
        "phone_home_display": _phone(p.get("phone_home", "")),
        "phone_cell": p.get("phone_cell", ""),
        "phone_cell_display": _phone(p.get("phone_cell", "")),
        "phone_work": p.get("phone_work", ""),
        "phone_work_display": _phone(p.get("phone_work", "")),
        "fax": p.get("fax", ""),
        "fax_display": _phone(p.get("fax", "")),
        "address": _address_block(p, "address"),
        "work_address": _address_block(p, "work_address"),
        "bar_number": p.get("bar_number", ""),
        "company_neq": p.get("company_neq", ""),
        "identity_verified": p.get("identity_verified", ""),
        "identity_verified_date": iso_mtl(_as_utc(p.get("identity_verified_date"))),
        "identity_verified_notes": p.get("identity_verified_notes", ""),
        "conflict_check": p.get("conflict_check", ""),
        "conflict_check_date": iso_mtl(_as_utc(p.get("conflict_check_date"))),
        "conflict_check_notes": p.get("conflict_check_notes", ""),
        # D7 (lot 4b): WHO decided each check. « mcp » = inscribed by this
        # connector — PRESUMED until the lawyer confirms it in the fiche;
        # record_kyc_status refuses to touch a check that is not presumed
        # but decided (the lawyer's attestation).
        **{
            f"{field}_{key}": value
            for field in kyc.FIELDS
            for key, value in (
                ("source", kyc.source_of(p, field)),
                ("presumed", kyc.is_presumed(p, field)),
                ("confirmed_at",
                 iso_mtl(_as_utc(p.get(kyc.confirmed_at_key(field))))),
            )
        },
        "kyc_document_ids": p.get("kyc_document_ids", []),
        "mandataires": p.get("mandataires", []),
        "notes": p.get("notes", ""),
        # Fiche fournisseur (1d) : servie seulement si le rôle courant est
        # un rôle payé (PAYEE_ROLES) ; un dossier dormant d'un ancien
        # fournisseur devenu client reste caché, comme sur la fiche web.
        **{
            field: (
                val
                if (
                    p.get("contact_role") in contact_roles.PAYEE_ROLES
                    and isinstance((val := p.get(field)), str)
                )
                else ""
            )
            for field in partie_model.SUPPLIER_RECORD_FIELDS
        },
        # Same gap as get_dossier: the card update_partie edits now carries
        # its etag and provenance.
        **_stamps(p),
    }
    return {"found": True, "partie": card, "dossiers": dossier_refs}


# ── 11. get_billing_snapshot ────────────────────────────────────────────

def _unbilled_by_dossier() -> tuple[list[dict], bool]:
    """Group the firm's unbilled work by dossier (PA-G09).

    Two bounded indexed reads (invoiced==False, date DESC — the /temps
    indexes) grouped in Python on the denormalized dossier labels; no
    per-dossier queries. The `non_facture` filter means « not yet
    invoiced » and INCLUDES non-billable time rows (their amount is zeroed
    at write) — hours re-apply `billable` so the breakdown matches
    get_unbilled_totals' semantics. The truncation flag is honest: past
    _FETCH_CAP unbilled rows, the breakdown can disagree with the exact
    aggregate totals beside it.
    """
    time_rows, time_cursor = time_entry_model.list_time_entries_page(
        billable_filter="non_facture", limit=_FETCH_CAP
    )
    exp_rows, exp_cursor = expense_model.list_expenses_page(
        billable_filter="non_facture", limit=_FETCH_CAP
    )
    per: dict[str, dict] = {}

    def _bucket(row: dict) -> dict:
        did = row.get("dossier_id", "")
        b = per.get(did)
        if b is None:
            b = per[did] = {
                "dossier_id": did,
                "file_number": row.get("dossier_file_number", ""),
                "title": row.get("dossier_title", ""),
                "unbilled_hours": 0.0,
                "_fees": 0,
                "_expenses": 0,
            }
        return b

    for e in time_rows:
        if not e.get("billable"):
            continue
        b = _bucket(e)
        b["unbilled_hours"] = round(
            b["unbilled_hours"] + float(e.get("hours") or 0), 1
        )
        b["_fees"] += int(e.get("amount") or 0)
    for e in exp_rows:
        b = _bucket(e)
        b["_expenses"] += int(e.get("amount") or 0)

    rows = []
    for b in sorted(
        per.values(), key=lambda r: r.get("file_number", ""), reverse=True
    ):
        row = {
            "dossier_id": b["dossier_id"],
            "file_number": b["file_number"],
            "title": b["title"],
            "unbilled_hours": b["unbilled_hours"],
        }
        _money(row, "unbilled_fees", b["_fees"])
        _money(row, "unbilled_expenses", b["_expenses"])
        rows.append(row)
    return rows, bool(time_cursor or exp_cursor)


def get_billing_snapshot(args: dict) -> dict:
    dossier_id = args.get("dossier_id")
    if not dossier_id:
        unbilled = time_entry_model.get_unbilled_totals()
        outstanding_rows = [
            inv
            for inv in invoice_model.list_invoices()
            if inv.get("status") in ("envoyée", "en_retard")
        ]
        payload: dict[str, Any] = {
            "scope": "global",
            "unbilled_hours": unbilled.get("hours", 0.0),
        }
        _money(payload, "unbilled", unbilled.get("amount", 0))
        # Unbilled DISBURSEMENTS were absent from the firm-wide figure
        # entirely (PA-G09) — the aggregation + its index already existed
        # for the /temps tab and simply was never called here.
        expense_unbilled = expense_model.get_filtered_expense_totals(
            billable_filter="non_facture"
        )
        _money(
            payload, "unbilled_expenses", expense_unbilled.get("amount", 0)
        )
        # Le total vient des MÊMES lignes que `outstanding_invoices`, et de
        # leur solde vivant : appeler get_outstanding_total ici referait la
        # lecture pour rien, et surtout laisserait deux mécanismes se
        # contredire dans une seule charge. La somme porte sur TOUTES les
        # lignes, jamais sur les 50 affichées — un total tronqué serait faux.
        # Une facture dont le solde ne se lit pas est refusée par son nom
        # AVANT la somme (2026-11-12) : jamais un total sans elle, jamais
        # l'erreur de int() qui citait la valeur.
        for inv in outstanding_rows:
            _refuse_unreadable_amount(inv, _UNREADABLE_READ)
        _money(payload, "outstanding",
               sum(_invoice_balance(inv) for inv in outstanding_rows))
        by_dossier, by_dossier_truncated = _unbilled_by_dossier()
        payload["by_dossier"] = by_dossier
        payload["by_dossier_truncated"] = by_dossier_truncated
        today = deadlines.today_mtl()
        payload["outstanding_invoices"] = [
            _invoice_row(inv, today=today)
            for inv in outstanding_rows[:_UNBILLED_ROW_CAP]
        ]
        payload["outstanding_invoices_truncated"] = (
            len(outstanding_rows) > _UNBILLED_ROW_CAP
        )
        return payload

    # Absence is data, not zeros: a bad dossier_id must not fabricate an
    # all-zero billing picture.
    if dossier_model.get_dossier(dossier_id) is None:
        return {"found": False, "dossier_id": dossier_id}

    time_summary = time_entry_model.get_time_summary(dossier_id)
    expense_summary = expense_model.get_expense_summary(dossier_id)
    invoice_summary = invoice_model.get_invoice_summary(dossier_id)

    payload = {
        "scope": "dossier",
        "found": True,
        "dossier_id": dossier_id,
        "total_hours": time_summary.get("total_hours", 0.0),
        "unbilled_hours": time_summary.get("unbilled_hours", 0.0),
        "invoice_count": invoice_summary.get("count", 0),
    }
    _money(payload, "total_billable", time_summary.get("total_billable_amount", 0))
    _money(payload, "unbilled_fees", time_summary.get("unbilled_amount", 0))
    _money(payload, "total_expenses", expense_summary.get("total_expenses", 0))
    _money(payload, "unbilled_expenses", expense_summary.get("unbilled_expenses", 0))
    _money(payload, "total_invoiced", invoice_summary.get("total_invoiced", 0))
    _money(payload, "total_paid", invoice_summary.get("total_paid", 0))
    _money(
        payload, "total_outstanding", invoice_summary.get("total_outstanding", 0)
    )

    entries = time_entry_model.get_unbilled_time_entries(dossier_id)
    entry_rows = []
    for e in entries[:_UNBILLED_ROW_CAP]:
        row = {
            "id": e.get("id", ""),
            "date": date_str(_as_utc(e.get("date"))),
            "description": e.get("description", ""),
            "hours": e.get("hours", 0.0),
        }
        _money(row, "rate", e.get("rate", 0))
        _money(row, "amount", e.get("amount", 0))
        entry_rows.append(row)
    payload["unbilled_time_entries"] = entry_rows
    payload["unbilled_time_entries_truncated"] = len(entries) > _UNBILLED_ROW_CAP

    expenses = expense_model.get_unbilled_expenses(dossier_id)
    expense_rows = []
    for e in expenses[:_UNBILLED_ROW_CAP]:
        row = {
            "id": e.get("id", ""),
            "date": date_str(_as_utc(e.get("date"))),
            "description": e.get("description", ""),
            "category": e.get("category", ""),
            "taxable": bool(e.get("taxable")),
        }
        _money(row, "amount", e.get("amount", 0))
        expense_rows.append(row)
    payload["unbilled_expenses_list"] = expense_rows
    payload["unbilled_expenses_list_truncated"] = len(expenses) > _UNBILLED_ROW_CAP
    return payload


# ── 11b. list_time_entries / list_expenses ─────────────────────────────

def _billing_window(args: dict) -> tuple[Optional[datetime], Optional[datetime]]:
    """Parse the optional date_from/date_to arguments into UTC midnights.

    `date` on timeentries/expenses is date-only midnight UTC, so plain UTC
    calendar boundaries are exact — the Montréal widened-window treatment
    (list_hearings) applies to true instants only, not here.
    """
    out: list[Optional[datetime]] = []
    for key in ("date_from", "date_to"):
        raw = args.get(key)
        if raw:
            d = _parse_iso_date(raw, key)
            out.append(datetime(d.year, d.month, d.day, tzinfo=timezone.utc))
        else:
            out.append(None)
    return out[0], out[1]


def _billing_rows(
    page_fn, dossier_id: Optional[str], billable_filter: Optional[str],
    date_from: Optional[datetime], date_to: Optional[datetime],
    cursor: Optional[str] = None,
) -> tuple[list[dict], bool]:
    """Fetch a bounded window of time entries/expenses, routing around the
    one combination the server-side indexes don't cover.

    dossier_id + billable_filter TOGETHER is explicitly unsupported by
    `_filtered_query` (each pairing would need its own composite index) —
    and the page functions swallow the FAILED_PRECONDITION into an empty
    list, so passing both through would silently return nothing. That
    combination fetches by dossier_id + dates and applies the flag filter
    in Python over the ≤200-row window instead.

    The incoming `cursor` resumes the SERVER scan. The window cursor the
    model hands back is deliberately NOT returned: in the Python-filtered
    branch it points past rows this function dropped, so minting the next
    page from it would skip them silently. Callers mint from the last row
    they actually return instead (see `_billing_page`).
    """
    if dossier_id and billable_filter:
        rows, window_cursor = page_fn(
            dossier_id=dossier_id, date_from=date_from, date_to=date_to,
            limit=_FETCH_CAP, cursor=cursor,
        )
        if billable_filter == "billable":
            rows = [e for e in rows if e.get("billable")]
        elif billable_filter == "non_facture":
            rows = [e for e in rows if not e.get("invoiced")]
    else:
        rows, window_cursor = page_fn(
            dossier_id=dossier_id, billable_filter=billable_filter,
            date_from=date_from, date_to=date_to, limit=_FETCH_CAP,
            cursor=cursor,
        )
    return rows, window_cursor is not None


def _billing_page(
    rows: list[dict], limit: int, window_full: bool
) -> tuple[list[dict], Optional[str], bool]:
    """Slice a billing window to `limit` and mint the next cursor.

    The key is (date, id) — the model's own server-side ordering, so a
    resumed scan lands exactly where this page stopped. A legacy row missing
    either component cannot mint a handle: rather than emit a cursor that
    would mis-position the reader, we return None and let `truncated` say
    there is more. Silent mis-positioning in a billing statement is worse
    than an honest dead end.
    """
    page = rows[:limit]
    has_more = len(rows) > limit or window_full
    next_cursor = None
    if has_more and page:
        last = page[-1]
        if last.get("date") and last.get("id"):
            next_cursor = encode_cursor([last["date"], last["id"]])
    return page, next_cursor, has_more


def list_time_entries(args: dict) -> dict:
    """Firm-wide or dossier-scoped time entries — billed AND unbilled.

    The gap this closes (PA-G04): an invoiced entry used to vanish from the
    connector permanently, and reconstructing a week firm-wide cost one
    get_billing_snapshot call per dossier.
    """
    limit = _limit_arg(args, 25)
    date_from, date_to = _billing_window(args)
    rows, window_full = _billing_rows(
        time_entry_model.list_time_entries_page,
        args.get("dossier_id"), args.get("billable_filter"),
        date_from, date_to, args.get("cursor"),
    )
    page, next_cursor, truncated = _billing_page(rows, limit, window_full)
    items = []
    for e in page:
        row = {
            "id": e.get("id", ""),
            "dossier_id": e.get("dossier_id", ""),
            "dossier_file_number": e.get("dossier_file_number", ""),
            "dossier_title": e.get("dossier_title", ""),
            "date": date_str(_as_utc(e.get("date"))),
            "description": e.get("description", ""),
            "hours": float(e.get("hours") or 0),
            "billable": bool(e.get("billable")),
            "invoiced": bool(e.get("invoiced")),
            "invoice_id": e.get("invoice_id") or None,
            **_phase_pair(e),
            # created_via comes from _stamps: the same stored value, now
            # over a wider vocabulary (see the schema description).
            **_stamps(e),
        }
        _money(row, "rate", e.get("rate", 0))
        _money(row, "amount", e.get("amount", 0))
        items.append(row)
    payload = _list_payload(items, truncated)
    payload["next_cursor"] = next_cursor
    return payload


def list_expenses(args: dict) -> dict:
    """Firm-wide or dossier-scoped disbursements — billed AND unbilled."""
    limit = _limit_arg(args, 25)
    date_from, date_to = _billing_window(args)
    rows, window_full = _billing_rows(
        expense_model.list_expenses_page,
        args.get("dossier_id"), args.get("billable_filter"),
        date_from, date_to, args.get("cursor"),
    )
    page, next_cursor, truncated = _billing_page(rows, limit, window_full)
    items = []
    for e in page:
        row = {
            "id": e.get("id", ""),
            "dossier_id": e.get("dossier_id", ""),
            "dossier_file_number": e.get("dossier_file_number", ""),
            "dossier_title": e.get("dossier_title", ""),
            "date": date_str(_as_utc(e.get("date"))),
            "description": e.get("description", ""),
            "category": e.get("category", ""),
            "taxable": bool(e.get("taxable")),
            "invoiced": bool(e.get("invoiced")),
            "invoice_id": e.get("invoice_id") or None,
            **_phase_pair(e),
            # created_via comes from _stamps: the same stored value, now
            # over a wider vocabulary (see the schema description).
            **_stamps(e),
        }
        _money(row, "amount", e.get("amount", 0))
        items.append(row)
    payload = _list_payload(items, truncated)
    payload["next_cursor"] = next_cursor
    return payload


# ── 11c. list_deletions ─────────────────────────────────────────────────

def list_deletions(args: dict) -> dict:
    """The append-only deletion trail (PA-G06) — newest first.

    Closes the vanishing-deadline hole: a hard-deleted task used to leave
    NO trace anywhere, so a briefing could not distinguish a deliberate
    withdrawal from an accidental deletion. The trail records deletions
    from the moment it shipped — silence about anything earlier, and an
    empty answer past the 200-event window means « not in the recent
    window », never « never deleted ».

    D7: the rows of ``audit_event.CONNECTOR_HIDDEN_ENTITY_TYPES`` (a proof
    of identity erased from a contact's fiche) never reach the connector —
    dropped right after the read, BEFORE the date filter and the
    ``truncated`` count, so neither a row nor its count leaks.
    """
    limit = _limit_arg(args, 25)
    rows = audit_event_model.list_recent(
        entity_type=args.get("entity_type"),
        dossier_id=args.get("dossier_id"),
        limit=_FETCH_CAP,
    )
    rows = [
        r for r in rows
        if r.get("entity_type")
        not in audit_event_model.CONNECTOR_HIDDEN_ENTITY_TYPES
    ]
    if args.get("date_from"):
        lo = _parse_iso_date(args["date_from"], "date_from")
        rows = [
            r
            for r in rows
            if (ts := _as_utc(r.get("at"))) is not None
            and ts.astimezone(MTL).date() >= lo
        ]
    truncated = len(rows) > limit
    items = []
    for r in rows[:limit]:
        snap = r.get("snapshot_min") or {}
        items.append({
            "id": r.get("id", ""),
            "at": iso_mtl(_as_utc(r.get("at"))),
            "entity_type": r.get("entity_type", ""),
            "entity_id": r.get("entity_id", ""),
            "dossier_id": r.get("dossier_id", ""),
            "title": snap.get("title", ""),
            "status": snap.get("status", ""),
        })
    return _list_payload(items, truncated)


# ── Invoice register (lot 4) ────────────────────────────────────────────
#
# « Impayé » is EXACTLY what get_outstanding_total sums server-side. The two
# definitions must stay identical, or the register and the billing snapshot
# disagree about money — the one contradiction a billing tool may never ship.
_INVOICE_UNPAID = ("envoyée", "en_retard")



def _order_invoices(rows: list[dict]) -> list[dict]:
    """Sort exactly as the model does server-side: date DESC, then id ASC.

    The MIXED directions are why this cannot use ``pagination.keyset_page``,
    whose single ``descending`` flag would order id DESC: a resumed page
    would then skip or repeat rows INSIDE a same-date group, and several
    invoices sharing one date is the normal case at month end. Two stable
    passes reproduce the server order — id ascending first, then date
    descending, which preserves the id order within each date.
    """
    by_id = sorted(rows, key=lambda r: str(r.get("id") or ""))
    return sorted(by_id, key=lambda r: _as_utc(r.get("date")) or _UTC_MIN,
                  reverse=True)


def _invoice_after_cursor(inv: dict, marker: Optional[tuple]) -> bool:
    """True when *inv* falls strictly after *marker* under date DESC, id ASC.

    Mirrors Firestore's ``start_after({"date": …, "id": …})`` on the same
    ordering, so the dossier-scoped (Python-paged) branch and the firm-wide
    (server-paged) branch consume and mint the SAME cursor token.
    """
    if marker is None:
        return True
    marker_date, marker_id = marker
    when = _as_utc(inv.get("date"))
    if when is None or marker_date is None:
        return True
    if when != marker_date:
        return when < marker_date
    return str(inv.get("id") or "") > str(marker_id)


def _invoice_cursor(inv: dict) -> Optional[str]:
    """Mint the resume token from a row, or None when it cannot key one."""
    when = _as_utc(inv.get("date"))
    if when and inv.get("id"):
        return encode_cursor([when, inv["id"]])
    return None


def list_invoices(args: dict) -> dict:
    """The invoice register — issued invoices, newest first.

    Routing is by argument, and the asymmetry is deliberate:

    * ``dossier_id`` given → the model's single-equality read (served by the
      automatic index) plus Python paging. Complete for any one file.
    * no ``dossier_id`` → ``list_invoices_page``, whose ``(date DESC, id ASC)``
      and ``(status, date DESC, id ASC)`` composite indexes are already
      deployed. Exact at any register size.

    ``status_group="impayée"`` runs TWO status-filtered queries and merges
    them, never a Firestore ``in`` + ``order_by`` + ``start_after``: that
    combination raises FAILED_PRECONDITION, which the model swallows into an
    empty list — a silently blank billing statement.
    """
    limit = _limit_arg(args, 25)
    dossier_id = (args.get("dossier_id") or "").strip()
    status = args.get("status")
    status_group = args.get("status_group")
    if status and status_group:
        raise ToolArgumentError(
            "`status` and `status_group` are mutually exclusive — pass one "
            "status, or the group, not both."
        )
    date_from, date_to = _billing_window(args)

    raw_cursor = args.get("cursor")
    decoded = decode_cursor(raw_cursor)
    marker: Optional[tuple] = None
    if decoded and len(decoded) == 2 and isinstance(decoded[0], datetime):
        marker = (decoded[0], str(decoded[1]))

    if status:
        statuses: tuple = (status,)
    elif status_group == "impayée":
        statuses = _INVOICE_UNPAID
    else:
        statuses = ()

    window_full = False
    if dossier_id:
        rows = invoice_model.list_invoices(
            dossier_id=dossier_id, date_from=date_from, date_to=date_to
        )
        if statuses:
            rows = [r for r in rows if r.get("status") in statuses]
    else:
        rows = []
        for one in (statuses or (None,)):
            window, nxt = invoice_model.list_invoices_page(
                status_filter=one, date_from=date_from, date_to=date_to,
                limit=_FETCH_CAP, cursor=raw_cursor,
            )
            rows.extend(window)
            window_full = window_full or nxt is not None

    rows = _order_invoices([r for r in rows if _invoice_after_cursor(r, marker)])
    page = rows[:limit]
    truncated = len(rows) > limit or window_full
    next_cursor = _invoice_cursor(page[-1]) if (truncated and page) else None

    today = deadlines.today_mtl()
    payload = _list_payload([_invoice_row(inv, today=today) for inv in page],
                            truncated)
    payload["next_cursor"] = next_cursor
    return payload


def _line_item_row(item: dict) -> dict:
    """One invoice line. Descriptions are rendered VERBATIM — they are what
    printed on the client's invoice, and paraphrasing one would misquote an
    accounting document."""
    row = {
        "id": item.get("id", ""),
        "type": item.get("type", ""),
        "source_id": item.get("source_id") or None,
        "date": date_str(_as_utc(item.get("date"))),
        "description": item.get("description", ""),
        "hours": float(item["hours"]) if item.get("hours") is not None else None,
        # The model's _default_line_item sets taxable=True; a missing key
        # must NOT read as « not taxable » — that is a tax error, silently.
        "taxable": bool(item.get("taxable", True)),
    }
    # Fee lines carry an hourly rate; expense lines have none. Emitted as
    # an explicit null rather than 0 — a zero rate is a rate.
    rate = item.get("rate")
    if rate is None:
        row["rate_cents"] = None
        row["rate_display"] = None
    else:
        _money(row, "rate", rate)
    _money(row, "amount", item.get("amount", 0))
    return row


def _write_off_row(event: dict) -> dict:
    """One write-off event of an invoice (lot 3a) — a « radiation » of its
    remainder, or the « contre_passation » that cancels one —, as the model
    validated it (``invoice.write_off_events``). Its reason is the lawyer's
    own text, served as stored; its stamps stay out. Since lot 3b, a
    radiation's credit note number — ``''`` on a contre_passation, which
    takes none."""
    row = {
        "id": event["id"],
        "kind": event["kind"],
        "date": date_str(event["date"]),
        "tax_claimed": event["tax_claimed"],
        "reverses_id": event["reverses_id"],
        "credit_note_number": str(event.get("credit_note_number") or ""),
        "reason": str(event.get("reason") or ""),
    }
    _money(row, "amount", event["amount"])
    _money(row, "gst_amount", event["gst_amount"])
    _money(row, "qst_amount", event["qst_amount"])
    return row


def get_invoice(args: dict) -> dict:
    """One invoice with its totals and its line items.

    Never the retired ``payment_terms`` (« Conditions », 2026-11-11 —
    ``models/invoice.py``), which an older invoice still stores.

    Since lot 3a, how a « payée » was settled (``settlement_label``,
    ``invoice.settlement_label``) and every write-off event in stored
    order (``write_offs``) — read once the row has refused an invoice whose
    events cannot be read."""
    invoice_id = args["invoice_id"]
    invoice, items = invoice_model.get_invoice_with_items(invoice_id)
    if invoice is None:
        return {"found": False, "invoice_id": invoice_id}

    # ONE Montréal day for the row's lateness and the transitions offered.
    today = deadlines.today_mtl()
    record = _invoice_row(invoice, today=today)
    record.update({
        "dossier_title": invoice.get("dossier_title", ""),
        "client_id": invoice.get("client_id", ""),
        "notes": invoice.get("notes", ""),
        "gst_rate_display": format_rate_fr(invoice.get("gst_rate", 0), 100),
        "qst_rate_display": format_rate_fr(invoice.get("qst_rate", 0), 1000),
    })
    for key in ("subtotal_fees", "subtotal_expenses", "subtotal",
                "gst_amount", "qst_amount", "retainer_applied"):
        _money(record, key, invoice.get(key, 0))

    line_items = [_line_item_row(i) for i in items]
    # The mandate's « la somme des postes égale son total » really concerns
    # the SUBTOTAL — `total` carries the taxes on top. Emitted as a flag so a
    # drift is visible to the reader instead of being silently re-added.
    lines_total = sum(int(i.get("amount") or 0) for i in items)
    record["line_items"] = line_items
    _money(record, "line_items_total", lines_total)
    record["subtotal_matches_line_items"] = (
        lines_total == int(invoice.get("subtotal", 0))
    )

    warnings: list[str] = []
    if not items and int(invoice.get("subtotal", 0)) != 0:
        # get_invoice_with_items swallows a subcollection read failure into
        # [], and create_invoice refuses to mint an invoice with no line —
        # so an empty list on a non-zero invoice is ALWAYS a read failure,
        # never data. Saying so beats rendering a plausible empty invoice.
        warnings.append(
            "Les postes de cette facture n'ont pas pu être lus : le total "
            "n'est pas nul mais aucun poste n'est revenu. Vérifiez la "
            "facture dans l'application avant de vous fier à ce détail."
        )
    record["warnings"] = warnings
    # Lot 3b: what update_invoice needs, from the read that fed it.
    record["etag"] = concurrency.etag_of(invoice)
    record["connector_transitions"] = _connector_transitions(invoice, today=today)
    record["void_reason"] = (
        str(invoice.get("void_reason") or "")
        if invoice.get("status") == "annulée" else None
    )
    record["created_via"] = str(invoice.get("created_via") or "")
    record["settlement_label"] = invoice_model.settlement_label(invoice)
    record["write_offs"] = [
        _write_off_row(e) for e in invoice_model.write_off_events(invoice)]
    return {"found": True, "invoice": record}


# ── 12. list_protocol_steps ─────────────────────────────────────────────

def _protocol_payload(p: dict, today: date, dossier: Optional[dict]) -> dict:
    variation = p.get("inscription_variation", "") or ""
    var_info = protocol_model.INSCRIPTION_VARIATIONS.get(variation) or {}
    return {
        "id": p.get("id", ""),
        "title": p.get("title", ""),
        "protocol_type": p.get("protocol_type", ""),
        "track": protocol_model.track_of(p),
        "status": p.get("status", ""),
        "inscription_variation": variation,
        "inscription_variation_label": var_info.get("label", ""),
        "court": p.get("court", ""),
        # The mismatch flag surfaces protocols created BEFORE the regime
        # gate (PA-D03) — a cq_simplifié tracking arts. 535.x on a Superior
        # Court file is a litigation risk the payload must not hide.
        "dossier_tribunal": (dossier or {}).get("tribunal", ""),
        "regime_mismatch": protocol_model.regime_mismatch(
            p.get("protocol_type", ""), dossier
        ),
        "start_date": date_str(_as_utc(p.get("start_date"))),
        "end_date": date_str(_as_utc(p.get("end_date"))),
        "notes": p.get("notes", ""),
        # WHO took it out of « actif » (lot 1a): « auto » = the completion
        # of its last step — the one closure reopening a step undoes by
        # itself; « web » / « mcp » / … = a deliberate status change; '' =
        # actif, or closed before the field existed.
        "closed_by": p.get("closed_by") or "",
        "closed_at": iso_mtl(_as_utc(p.get("closed_at"))),
        "steps": [_step_row(s, today, dossier=dossier) for s in p.get("steps", [])],
        **_stamps(p),
    }


def list_protocol_steps(args: dict) -> dict:
    dossier_id = args["dossier_id"]
    include_history = bool(args.get("include_history", False))
    today = deadlines.today_mtl()

    # Derived-only overdue status (never calls check_overdue_steps, which
    # writes to Firestore — see Phase I non-goals).
    active = protocol_model.get_protocol_for_dossier(dossier_id, active_only=True)
    dossier = dossier_model.get_dossier(dossier_id)

    protocols: list[dict] = []
    if include_history:
        for meta in protocol_model.list_protocols_for_dossier(dossier_id)[:10]:
            full = protocol_model.get_protocol(meta.get("id", ""))
            if full:
                protocols.append(full)
    elif active:
        protocols.append(active)

    return {
        "dossier_id": dossier_id,
        "has_active_protocol": active is not None,
        "protocols": [_protocol_payload(p, today, dossier) for p in protocols],
    }


# ── 13. compute_judicial_deadline ───────────────────────────────────────

def compute_judicial_deadline(args: dict) -> dict:
    start = _parse_iso_date(args["start_date"], "start_date")
    delay_days = int(args["delay_days"])
    direction = args["direction"]

    if direction == "after":
        raw = start + timedelta(days=delay_days)
    else:
        raw = start - timedelta(days=delay_days)
    deadline = deadlines.compute_deadline(start, delay_days, direction)
    was_adjusted = deadline != raw

    adjustment_reason: Optional[str] = None
    if was_adjusted:
        if raw.weekday() == 5:
            landed = "un samedi"
        elif raw.weekday() == 6:
            landed = "un dimanche"
        elif raw in deadlines.get_quebec_holidays(
            raw.year, regime=deadlines.CIVIL
        ):
            landed = "un jour férié québécois"
        elif deadlines.is_art_82_day(raw):
            landed = (
                "le 26 décembre ou le 2 janvier, jour non juridique en "
                "procédure civile (art. 82 C.p.c.)"
            )
        else:
            landed = "un jour non juridique"
        if direction == "after":
            adjustment_reason = (
                f"{raw.isoformat()} est {landed} ; "
                "prolongé au jour ouvrable suivant le plus proche (art. 83 al. 3 C.p.c.)"
            )
        else:
            adjustment_reason = (
                f"{raw.isoformat()} est {landed} ; "
                "reculé par prudence au jour ouvrable précédent "
                "(l'art. 83 al. 3 C.p.c. vise les délais prospectifs ; "
                "vérifier le texte ou l'ordonnance applicable pour ce délai à rebours)"
            )
        # The extension can ALSO pass over a weekday 26 December / 2 January
        # (raw on 25 Dec or 1 Jan, a Saturday before them…). Named, or a
        # reader sees a Friday skipped with no stated cause and « corrects »
        # the date back. Weekend art. 82 days need no mention: skipped anyway.
        step = 1 if direction == "after" else -1
        skipped_82 = [
            day
            for day in (
                raw + timedelta(days=i * step)
                for i in range(1, abs((deadline - raw).days))
            )
            if deadlines.is_art_82_day(day) and day.weekday() < 5
        ]
        if skipped_82:
            adjustment_reason += (
                f" ; {', '.join(day.isoformat() for day in skipped_82)} également "
                "sauté — les 26 décembre et 2 janvier sont non juridiques en "
                "procédure civile chaque année (art. 82 C.p.c.)"
            )

    return {
        "start_date": start.isoformat(),
        "delay_days": delay_days,
        "direction": direction,
        "raw_date": raw.isoformat(),
        "deadline": deadline.isoformat(),
        "was_adjusted": was_adjusted,
        "adjustment_reason": adjustment_reason,
    }


# ── 14. parse_court_file_number ─────────────────────────────────────────

def parse_court_file_number(args: dict) -> dict:
    result = reference.parse_court_file_number(args["court_file_number"])
    greffe = result.get("greffe") or {}
    juridiction = result.get("juridiction") or {}
    # An alpha prefix (TAL-594531…) resolves to a _FORUMS entry — its name
    # fills the same nullable `tribunal` key the judicial path uses, so a
    # client asking « which tribunal » gets the answer either way (PA-D09).
    forum = result.get("forum") or {}
    out = {
        "greffe_number": result.get("greffe_number"),
        "juridiction_number": result.get("juridiction_number"),
        "palais_de_justice": greffe.get("palais_de_justice"),
        "district_judiciaire": greffe.get("district_judiciaire"),
        "point_de_service": greffe.get("point_de_service"),
        "tribunal": juridiction.get("tribunal") or forum.get("name"),
        "competence": juridiction.get("competence"),
        "greffe_type": juridiction.get("greffe_type"),
        "is_administrative": bool(result.get("is_administrative")),
        "parse_error": result.get("parse_error"),
    }
    if result.get("format_warning"):
        out["format_warning"] = result["format_warning"]
    return out


# ── 15. get_trust_balance ────────────────────────────────────────────────


def get_trust_balance(args: dict) -> dict:
    """Trust balances held for a dossier, per client (book / cleared / in
    transit). Absence is data: a bad dossier_id returns found=False, never
    all-zeros."""
    dossier_id = args.get("dossier_id")
    if dossier_model.get_dossier(dossier_id) is None:
        return {"found": False, "dossier_id": dossier_id}
    dossier = dossier_model.get_dossier(dossier_id)
    summary = trust_model.get_trust_summary(dossier_id)
    payload: dict[str, Any] = {
        "found": True,
        "dossier_id": dossier_id,
        "file_number": dossier.get("file_number", ""),
        "title": dossier.get("title", ""),
        "has_trust": summary["has_trust"],
    }
    _money(payload, "total", summary["total_cents"])
    by_client = []
    for c in summary["by_client"]:
        row = {"client_id": c["client_id"], "client_name": c["client_name"]}
        _money(row, "book", c["book_cents"])
        _money(row, "cleared", c["cleared_cents"])
        _money(row, "in_transit", c["in_transit_cents"])
        by_client.append(row)
    payload["by_client"] = by_client
    return payload


# ── 16. list_trust_transactions ──────────────────────────────────────────


def _parse_ymd(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# The accounting-entity fields each list_trust_transactions row also carries
# (mcp.output_schemas._TRUST_ROW_EXTRA, the same names).
_TRUST_LIST_EXTRA = (
    "account_id", "dossier_id", "client_id", "reference", "description",
    "invoice_id", "reverses_id", "reversed_by_id", "created_via",
    "cleared_via",
)


def list_trust_transactions(args: dict) -> dict:
    """The trust register — carte-client (dossier_id + client_id) or the full
    journal. date / cleared_date are date-only via date_str; never emits the
    bank transit or account number (spec §9.4)."""
    limit = _limit_arg(args, 25)
    # NEWEST FIRST (G07 companion): the model orders by sequence ASCENDING,
    # so `limit=limit+1` used to return the 25 OLDEST register movements —
    # the exact opposite of « what's the current trust posture ». A bare
    # account_id rides the DESC composite index (list_transactions_page,
    # correct at any register size); every other shape has ASC-only indexes,
    # so it fetches a bounded window and re-sorts in Python — honest only
    # up to the window, hence the widened fetch + truncation flag.
    plain_account = bool(
        args.get("account_id")
        and not args.get("dossier_id")
        and not args.get("client_id")
        and not args.get("status")
        and not args.get("date_from")
        and not args.get("date_to")
    )
    if plain_account:
        rows, next_cursor = trust_model.list_transactions_page(
            args["account_id"], cursor=args.get("cursor"), limit=limit
        )
        truncated = next_cursor is not None
    else:
        # No cursor on the filtered shapes, deliberately: their indexes are
        # ASC-only, so resuming newest-first would need a new composite one
        # — forbidden for an MCP-only query. Emitting a cursor that silently
        # walked the register the wrong way round would be worse than
        # admitting the window is all there is. The description says so.
        next_cursor = None
        rows = trust_model.list_transactions(
            account_id=args.get("account_id"),
            dossier_id=args.get("dossier_id"),
            client_id=args.get("client_id"),
            date_from=_parse_ymd(args.get("date_from")),
            date_to=_parse_ymd(args.get("date_to")),
            status=args.get("status"),
            limit=_FETCH_CAP,
        )
        truncated = len(rows) > limit
        rows.sort(
            key=lambda r: (r.get("account_id", ""), r.get("sequence") or 0),
            reverse=True,
        )
    out = []
    for r in rows[:limit]:
        item = {
            "id": r.get("id", ""),
            "sequence": r.get("sequence", 0),
            "date": date_str(_as_utc(r.get("date"))),
            "file_number": r.get("dossier_file_number", ""),
            "counterparty": r.get("counterparty", ""),
            "client_name": r.get("client_name", ""),
            "purpose": r.get("purpose", ""),
            "method": r.get("method", ""),
            "direction": r.get("direction", ""),
            "status": r.get("status", ""),
            "cleared_date": date_str(_as_utc(r.get("cleared_date"))),
            "reversed": bool(r.get("reversed_by_id")),
            "balance_after_account_cents": int(r.get("balance_after_account", 0)),
            "balance_after_client_cents": int(r.get("balance_after_client", 0)),
        }
        _money(item, "amount", r.get("amount", 0))
        # What the trust writes record and the clearing matches against the
        # statement (finitions, contracts-3) — the accounting entity's own
        # builder, so the read and the write results name them alike.
        register = _trust_register_row(r)
        item.update({k: register[k] for k in _TRUST_LIST_EXTRA})
        out.append(item)
    return {
        "transactions": out,
        "count": len(out),
        "truncated": truncated,
        "next_cursor": next_cursor,
    }


# ── 17. get_trust_snapshot ───────────────────────────────────────────────


def get_trust_snapshot(args: dict) -> dict:
    """Firm-wide trust picture (mirrors get_billing_snapshot). Emits account
    name + institution but NEVER the transit or account number (spec §9.4).

    Reconciliation state is per account (a reconciled account no longer
    masks a never-reconciled sibling), outstanding cheques are LISTED with
    their dates (stale-cheque monitoring sits in the same regulation as the
    monthly reconciliation), and by_dossier answers « which files hold
    trust money » without one get_trust_balance call per dossier."""
    snap = trust_model.get_firm_trust_snapshot()
    accounts = []
    for a in snap.get("accounts", []):
        row = {
            "id": a.get("id", ""),
            "name": a.get("name", ""),
            "institution": a.get("institution", ""),
            "account_type": a.get("account_type", ""),
            "last_reconciliation_date": date_str(
                a.get("last_reconciliation_date")
            ),
            "never_reconciled": bool(a.get("never_reconciled")),
            "reconciliation_overdue": bool(a.get("reconciliation_overdue")),
        }
        _money(row, "book_balance", a.get("book_balance", 0))
        _money(row, "bank_balance", a.get("bank_balance", 0))
        accounts.append(row)

    cheques = []
    outstanding_rows = snap.get("outstanding_rows", [])
    for e in outstanding_rows[:_UNBILLED_ROW_CAP]:
        cheque = {
            "id": e.get("id", ""),
            "account_id": e.get("account_id", ""),
            "date": date_str(_as_utc(e.get("date"))),
            "reference": e.get("reference", ""),
            "counterparty": e.get("counterparty", ""),
            "dossier_file_number": e.get("dossier_file_number", ""),
        }
        _money(cheque, "amount", e.get("amount", 0))
        cheques.append(cheque)

    dossier_rows = trust_model.list_dossiers_with_trust()
    by_dossier = []
    for d in dossier_rows[:_UNBILLED_ROW_CAP]:
        row = {
            "dossier_id": d.get("dossier_id", ""),
            "file_number": d.get("file_number", ""),
            "title": d.get("title", ""),
            "status": d.get("status", ""),
        }
        _money(row, "book_balance", d.get("book_cents", 0))
        _money(row, "cleared_balance", d.get("cleared_cents", 0))
        by_dossier.append(row)

    payload: dict[str, Any] = {"accounts": accounts}
    _money(payload, "total_held", snap.get("total_held_cents", 0))
    payload["outstanding_count"] = snap.get("outstanding_count", 0)
    _money(payload, "outstanding_total", snap.get("outstanding_total_cents", 0))
    payload["outstanding_cheques"] = cheques
    payload["outstanding_cheques_truncated"] = (
        len(outstanding_rows) > _UNBILLED_ROW_CAP
    )
    payload["in_transit_count"] = snap.get("in_transit_count", 0)
    _money(payload, "in_transit_total", snap.get("in_transit_total_cents", 0))
    payload["by_dossier"] = by_dossier
    payload["by_dossier_truncated"] = len(dossier_rows) > _UNBILLED_ROW_CAP
    payload["last_reconciliation_date"] = date_str(snap.get("last_reconciliation_date"))
    payload["reconciliation_overdue"] = bool(snap.get("reconciliation_overdue"))
    payload["reconciliation_never_performed"] = bool(
        snap.get("reconciliation_never_performed")
    )
    return payload


# ════════════════════════════════════════════════════════════════════════
# WRITE TOOLS — the only handlers below this line mutate Firestore.
# Both write the `notes` collection and nothing else, and both MUST bump
# the dossier's DAV CTag (see the module docstring).
# ════════════════════════════════════════════════════════════════════════

# Markdown autolinks Word-processor-free research text is full of. They are
# converted to inline-link syntax BEFORE storage because security.sanitize
# deletes every `<…>` run: `<https://canlii.ca/t/abc>` would otherwise be
# silently erased, taking the citation with it.
_AUTOLINK_URL_RE = re.compile(r"<((?:https?|ftp)://[^<>\s]+)>")
_AUTOLINK_MAILTO_RE = re.compile(r"<mailto:([^<>\s]+)>")
# The bare-address autolink (`<jean@exemple.ca>`) is recognised by a LINEAR
# scan, never a regex (finitions, robustness-2). The pattern it replaces,
# `<([^<>\s@]+@[^<>\s@]+\.[^<>\s@]+)>`, was QUADRATIC — the class after
# « @ » also matches « . », so `<a@` + `b.`×n with no closing « > » tried
# every split point and rescanned the tail: the normalize_email ReDoS
# (utils/validators.py), in a new home. Harmless while its callers were capped at 20 000
# characters (~0,8 s); update_note and edit_analyse (99 000) and
# create_document (60 000) pass far longer text through it — 20 s holding
# the GIL for one call, every thread of the gunicorn worker frozen.
# _email_autolinks recognises the identical language in one pass.


def _is_email_autolink(inner: str) -> bool:
    """True for the text between « < » and « > » of a bare-address autolink
    — exactly the language of the retired regex: no whitespace (its
    backslash-s class, i.e. ``str.isspace``), no « < » / « > », ONE « @ », a
    non-empty local part, and a « . » strictly inside the domain."""
    if not inner or any(ch.isspace() or ch in "<>" for ch in inner):
        return False
    local, at, domain = inner.partition("@")
    return bool(local and at and "@" not in domain and "." in domain[1:-1])


def _email_autolinks(text: str) -> str:
    """Rewrite every `<addr@domain.tld>` as `[addr@domain.tld](mailto:…)`,
    scanning left to right like ``re.sub`` (leftmost, non-overlapping). Each
    « < » is a candidate ending at the FIRST « > » after it — another « < »
    before that « > » moves the candidate there. The next « > » is found
    once and reused while the scan stays before it, so the whole pass is
    linear in the text."""
    out: list[str] = []
    kept = 0
    close = -1
    start = text.find("<")
    while start != -1:
        if close <= start:
            close = text.find(">", start + 1)
            if close == -1:
                break
        following = text.find("<", start + 1, close)
        if following != -1:
            start = following
            continue
        inner = text[start + 1:close]
        if _is_email_autolink(inner):
            out.append(text[kept:start])
            out.append(f"[{inner}](mailto:{inner})")
            kept = close + 1
            start = text.find("<", kept)
        else:
            start = text.find("<", start + 1)
    out.append(text[kept:])
    return "".join(out)

_PROVENANCE_SEPARATOR = "\n\n---\n\n"


def _general_scope() -> dict:
    """« Général » as a dossier-shaped dict: no labels, always DAV-visible.

    Its collection has no lifecycle, so it is never drained the way a closed
    dossier is — a general note always reaches the phone.
    """
    return {"id": "", "file_number": "", "title": "", "status": "actif"}


def _today_mtl() -> date:
    """Today's Montréal calendar date (a note is stamped in local time)."""
    return datetime.now(MTL).date()


def _normalize_markdown(text: str) -> str:
    """Rewrite Markdown autolinks into inline-link syntax.

    Purely additive to the text's meaning: `<https://x>` and `[https://x](https://x)`
    render identically, but only the second survives the tag stripper.
    """
    text = _AUTOLINK_URL_RE.sub(lambda m: f"[{m.group(1)}]({m.group(1)})", text)
    text = _AUTOLINK_MAILTO_RE.sub(
        lambda m: f"[{m.group(1)}](mailto:{m.group(1)})", text
    )
    return _email_autolinks(text)


def _survives_storage(text: str, limit: int) -> bool:
    """True when ``security.sanitize`` would store *text* byte-identically.

    Checked with the REAL sanitizer rather than a re-implementation of its
    regex: the whole point is that the handler's prediction cannot drift
    from what actually happens on the way to Firestore.
    """
    return sanitize(text, max_length=limit) == text


# Deliberately free of any excerpt of the note. The message is returned to
# the client AND recorded on the `mcp.tool.*` span by `span()`'s
# record_exception, so an excerpt here would ship privileged legal research
# to Cloud Trace. Claude already holds the text it sent and can re-read the
# stored note with get_note, so a description beats a sample.
_CHEVRON_ADVICE = (
    "Réécrivez sans chevrons : utilisez [texte](url) pour les liens et "
    "« inférieur à » / « supérieur à » pour les comparaisons."
)


def _clean_note_text(raw: str, field: str) -> str:
    """Normalize autolinks, then refuse anything the sanitizer would eat.

    ``security.sanitize`` deletes every ``<…>`` run, so `a < b et b > c`
    loses « < b et b > » with no error and no signal — the caller would
    believe the research was saved intact. Normalization rescues autolinks;
    whatever still would not survive is refused LOUDLY.
    """
    cleaned = _normalize_markdown(raw)
    if not _survives_storage(cleaned, note_model.CONTENT_MAX_LENGTH):
        raise ToolArgumentError(
            f"« {field} » contient du texte entre chevrons qui serait "
            f"supprimé à l'enregistrement. {_CHEVRON_ADVICE}"
        )
    return cleaned


def _dav_resync(
    entity_id: str,
    *,
    old_dossier_id: Optional[str],
    new_dossier_id: Optional[str],
    created: bool,
) -> tuple[bool, bool]:
    """Tell DavX5 about one committed write; return ``(new_ok, old_ok)``.

    Runs ``dav.sync.relocation_plan`` — the ONE statement of the order
    (tombstone old → bump old → un-tombstone new → bump new on a move;
    un-tombstone + bump on a creation; a bump otherwise), shared with
    ``dav.sync.relocate_resource`` — through THIS module's primitives, so
    a test that patches ``handlers.bump_ctag`` sees every step.

    Each step runs in its OWN guard and every step is attempted: the write
    is ALREADY committed when this runs, so a failure must be reported,
    never raised — an exception escaping here would reach
    ``endpoint._tools_call`` as a retryable error and the model would
    write twice. It also keeps the halves independent: an old collection
    that cannot be told the resource left must not stop the new one from
    learning it arrived. ``new_ok`` — every step on the NEW collection
    succeeded (the caller's ``ctag_bumped``); ``old_ok`` — every step on
    the OLD one did (``True`` when there was no move).
    """
    from utils.logging_setup import log_unexpected

    new_scope = collection_for(new_dossier_id)
    try:
        plan = relocation_plan(
            entity_id,
            old_dossier_id=old_dossier_id,
            new_dossier_id=new_dossier_id,
            created=created,
        )
    except Exception:
        log_unexpected("mcp write: DAV resync could not be planned")
        return False, False
    steps = {
        "bump_ctag": bump_ctag,       # read here, per call: a patch still applies
        "record_tombstone": lambda coll: record_tombstone(coll, entity_id),
        "remove_tombstone": lambda coll: remove_tombstone(coll, entity_id),
    }
    new_ok = old_ok = True
    for operation, collection in plan:
        try:
            steps[operation](collection)
        except Exception:
            log_unexpected(
                "mcp write: DAV resync step failed",
                step=operation, collection=collection,
            )
            if collection == new_scope:
                new_ok = False
            else:
                old_ok = False
    return new_ok, old_ok


def _bump_note_ctag(dossier_id: str, note_id: str, *, created: bool) -> bool:
    """Bump the dossier collection's CTag; return whether it succeeded.

    Deliberately swallows its own failure. The note is ALREADY committed by
    the time this runs, and letting the exception escape would hit
    ``endpoint._tools_call``'s blanket ``except Exception``, reporting a
    committed write as a failure — the model would retry and duplicate the
    note in a client's file. The caller surfaces the outcome as
    ``dav_synced`` instead.

    A write that does not move the record: :func:`_dav_resync` with the
    same dossier on both sides — on a creation, the stale tombstone a
    recycled id could still carry is removed first (RFC 6578 requires one
    response per href, and the sync-collection builder skips a tombstoned
    id).
    """
    new_ok, _ = _dav_resync(
        note_id, old_dossier_id=dossier_id, new_dossier_id=dossier_id,
        created=created,
    )
    return new_ok


def _write_result(
    note: dict, *, created: bool, dossier: Optional[dict],
) -> dict:
    """Shared success payload for both write tools.

    *dossier* is ``None`` only when the lookup itself failed (append path —
    ``get_dossier`` swallows read errors and returns ``None``). That is NOT
    the same as a closed dossier and must not be reported as one: the note
    exists and carries a dossier_id, so the collection almost certainly
    exists too. Claim nothing about visibility in that case.

    The CTag bump belongs here and not to the model: ``models/note.py``
    never imports ``dav/``, so a write that stops at the model is visible
    in the application and never reaches the phone.
    """
    dossier_id = note.get("dossier_id", "")
    bumped = _bump_note_ctag(
        dossier_id, note.get("id", ""), created=created
    )
    status = dossier.get("status", "") if dossier is not None else None
    # The per-dossier DAV collection only exposes live resources for
    # actif/en_attente dossiers, so a note on a closed file is stored and
    # visible in the web UI but never reaches the phone. Say so rather than
    # letting the user discover it.
    dav_visible = status is None or status in ACTIVE_DOSSIER_STATUSES
    payload: dict[str, Any] = {
        "created" if created else "appended": True,
        "note": {
            "id": note.get("id", ""),
            "dossier_id": dossier_id,
            "dossier_file_number": note.get("dossier_file_number", ""),
            "dossier_title": note.get("dossier_title", ""),
            "title": note.get("title", ""),
            "category": note.get("category", ""),
            "content_length": len(note.get("content", "") or ""),
            # The note AS WRITTEN — so the etag is the new one.
            **_stamps(note),
        },
        # Two distinct facts, deliberately not collapsed into one: whether
        # the sync trigger actually fired, and whether the phone will ever
        # see the result. A closed dossier bumps fine but stays invisible.
        "ctag_bumped": bumped,
        "dav_synced": bumped and dav_visible,
        "warnings": [],
    }
    if not bumped:
        payload["warnings"].append(
            "La note est enregistrée, mais la synchronisation DavX5 n'a pas pu "
            "être déclenchée. Elle apparaîtra sur l'appareil au prochain "
            "changement dans ce dossier. Ne pas réessayer l'écriture."
        )
    if not dav_visible:
        payload["warnings"].append(
            f"Le dossier est « {status} » : la note est enregistrée et visible "
            "dans l'application, mais les dossiers fermés ou archivés ne sont "
            "pas exposés à DavX5, donc elle n'apparaîtra pas sur le téléphone."
        )
    return payload


# ── 24. get_coverage_report ─────────────────────────────────────────────


def _coverage_dossier_view(d: dict) -> dict:
    """The projection the pure checks consume — plain data, no model calls.

    Derived values (prescription status, the taxonomy flag, valeur) are
    resolved HERE, once, so ``mcp/coverage.py`` stays importable without a
    Firestore client.
    """
    action = taxonomie.get_action(d.get("action", "") or "")
    return {
        "id": d.get("id", ""),
        "file_number": d.get("file_number", ""),
        "title": d.get("title", ""),
        "status": d.get("status", ""),
        "forum_type": d.get("forum_type") or "judiciaire",
        "tribunal": d.get("tribunal", ""),
        "court_file_number": d.get("court_file_number", ""),
        "action": d.get("action", ""),
        "action_a_valider": bool(action.a_valider) if action else False,
        "valeur_cents": d.get("valeur"),
        "prescription_status": dossier_model.derive_prescription(d)["status"],
        "opposing_parties": d.get("opposing_parties") or [],
        "significations": d.get("significations") or [],
        "client_ids": [c for c in (d.get("client_ids") or []) if c],
    }


def get_coverage_report(args: dict) -> dict:
    """Firm-wide hygiene sweep — which open files are missing something.

    Six round-trips for the whole firm, instead of one get_dossier per
    dossier. Every finding is an OBSERVATION, never an instruction. Each
    detail string points at the application and, where a connector write
    does the same, names it beside (truth-8, finitions — the IMP-07
    convention): the connector CAN create a protocol (``create_protocol``),
    record a signification (``record_signification``), complete the
    recourse (``complete_dossier`` / ``update_dossier``) and close a task
    left open on a closed file (``complete_task``). It can only INSCRIBE an
    identity or conflict check as PRESUMED (``record_kyc_status``), which
    this report keeps OPEN until the lawyer confirms it in the fiche — the
    one finding a connector write never closes. (This docstring said the
    connector « cannot create a protocol, verify an identity or file a
    signification » until the finitions: false since lot 1b, July 2026 and
    lot 4b respectively.)
    """
    status = args.get("status", "actif")
    limit = _limit_arg(args, 25)
    requested = args.get("checks")

    scoped = dossier_model.list_dossiers(status_filter=status)
    views = [_coverage_dossier_view(d) for d in scoped]

    # ── Context, and the two guards that matter more than any check ─────
    skip: set = set()
    protocols = protocol_model.list_protocols(status_filter="actif")
    by_dossier: dict = {}
    for p in protocols:
        if protocol_model.track_of(p) != protocol_model.TRACK_INSTANCE:
            continue
        did = p.get("dossier_id", "")
        if did:
            by_dossier[did] = {
                "protocol_type": p.get("protocol_type", ""),
                "regime_mismatch": protocol_model.regime_mismatch(
                    p.get("protocol_type", ""),
                    next((d for d in scoped if d.get("id") == did), None),
                ),
            }
    # list_protocols swallows a read failure into []. Left unguarded,
    # PROTO_ABSENT would then fire on EVERY dossier in scope — a
    # false-manquement storm on a compliance report, which is worse than
    # reporting nothing.
    protocol_index_complete = bool(protocols) or not views
    if not protocol_index_complete:
        skip.update({"PROTO_ABSENT", "PROTO_REGIME"})

    client_ids = [cid for v in views for cid in v["client_ids"]]
    parties = partie_model.get_parties_bulk(client_ids) if client_ids else {}
    # Same reasoning, and the stake is higher: never report a client as
    # unverified because a read failed. That is a regulatory accusation.
    kyc_checked = bool(parties) or not client_ids
    kyc_reason = ""
    if not kyc_checked:
        skip.update({"CONFLIT_NON_VERIFIE", "IDENTITE_NON_VERIFIEE",
                     "CLIENT_INTROUVABLE"})
        kyc_reason = (
            "Les fiches des clients n'ont pas pu être lues ; les contrôles "
            "déontologiques sont écartés de ce rapport."
        )

    if requested:
        skip.update(set(coverage.ALL_CODES) - set(requested))

    ctx = {
        "active_protocol_dossiers": set(by_dossier),
        "active_protocols_by_dossier": by_dossier,
        "clients_of": lambda v: [
            parties[cid] for cid in v["client_ids"] if cid in parties
        ],
        "missing_clients_of": lambda v: [
            cid for cid in v["client_ids"] if cid not in parties
        ],
    }

    items = []
    by_code: dict = {}
    manquements = signalements = 0
    for view in views:
        findings = coverage.run_checks(view, ctx, skip=frozenset(skip))
        if not findings:
            continue
        for f in findings:
            by_code[f["code"]] = by_code.get(f["code"], 0) + 1
            if f["severity"] == coverage.MANQUEMENT:
                manquements += 1
            else:
                signalements += 1
        items.append({
            "dossier_id": view["id"],
            "file_number": view["file_number"],
            "title": view["title"],
            "status": view["status"],
            "manquements": sum(
                1 for f in findings if f["severity"] == coverage.MANQUEMENT
            ),
            "signalements": sum(
                1 for f in findings if f["severity"] == coverage.SIGNALEMENT
            ),
            "findings": findings,
        })

    # ── Cross-scope: the ghost task on a closed file ────────────────────
    # These fire on CLOSED dossiers, so under the default « actif » filter
    # they could never appear. One unfiltered dossier read classifies them.
    cross: list[dict] = []
    if "TACHE_OUVERTE_DOSSIER_FERME" not in skip or \
            "PROTO_ACTIF_DOSSIER_FERME" not in skip:
        closed = {
            d.get("id", ""): d for d in dossier_model.list_dossiers()
            if d.get("status") in coverage.CLOSED_STATUSES
        }
        if closed:
            if "TACHE_OUVERTE_DOSSIER_FERME" not in skip:
                open_tasks: list[dict] = []
                for st in ("à_faire", "en_cours"):
                    open_tasks.extend(task_model.list_tasks_by_status(st))
                stale: dict = {}
                for t in open_tasks:
                    did = t.get("dossier_id") or ""
                    if did in closed:
                        stale[did] = stale.get(did, 0) + 1
                for did, count in stale.items():
                    cross.append(_cross_finding(
                        "TACHE_OUVERTE_DOSSIER_FERME", closed[did],
                        f"{count} tâche(s) encore active(s) sur un dossier "
                        f"« {closed[did].get('status', '')} ». Fermez-les ou "
                        "rouvrez le dossier dans l'application — ou par "
                        "complete_task (terminée, annulée) ou "
                        "set_dossier_status.",
                    ))
            if "PROTO_ACTIF_DOSSIER_FERME" not in skip and protocol_index_complete:
                for did in by_dossier:
                    if did in closed:
                        cross.append(_cross_finding(
                            "PROTO_ACTIF_DOSSIER_FERME", closed[did],
                            "Protocole encore actif sur un dossier "
                            f"« {closed[did].get('status', '')} ».",
                        ))
    for f in cross:
        by_code[f["code"]] = by_code.get(f["code"], 0) + 1

    page, next_cursor, truncated = _cabinet_page(
        items, args, limit, key=lambda r: (r["file_number"], r["dossier_id"])
    )
    ran = [c for c in coverage.ALL_CODES if c not in skip]
    return {
        "scope": {
            "status": status,
            "dossiers_examined": len(views),
            "checks_run": ran,
            "checks_skipped": sorted(skip),
        },
        "summary": {
            "dossiers_with_findings": len(items),
            "manquements": manquements,
            "signalements": signalements,
            "by_code": [
                {
                    "code": code,
                    "label": coverage.LABEL_BY_CODE.get(code, code),
                    "severity": coverage.SEVERITY_BY_CODE.get(code, ""),
                    "count": count,
                }
                for code, count in sorted(by_code.items())
            ],
        },
        "items": page,
        "count": len(page),
        "truncated": truncated,
        "next_cursor": next_cursor,
        "cross_scope_findings": cross,
        "data_completeness": {
            "protocol_index_complete": protocol_index_complete,
            "kyc_checked": kyc_checked,
            "kyc_reason": kyc_reason,
        },
    }


def _cross_finding(code: str, dossier: dict, detail: str) -> dict:
    return {
        "code": code,
        "severity": coverage.SEVERITY_BY_CODE.get(code, coverage.SIGNALEMENT),
        "label": coverage.LABEL_BY_CODE.get(code, code),
        "dossier_id": dossier.get("id", ""),
        "file_number": dossier.get("file_number", ""),
        "title": dossier.get("title", ""),
        "status": dossier.get("status", ""),
        "detail": detail,
    }


# ── 18. create_note (WRITE) ─────────────────────────────────────────────

def create_note(args: dict) -> dict:
    return run_write("create_note", args, lambda: _create_note_impl(args))


def _create_note_impl(args: dict) -> dict:
    # An ABSENT dossier_id means « Général ». A SUPPLIED one must resolve:
    # models/note._validate no longer requires a dossier, so a hallucinated
    # UUID would otherwise be silently downgraded to a general note instead
    # of erroring — research filed where nobody will look for it. The
    # refusal message (advice tail included) is byte-identical to the
    # pre-consolidation inline block.
    dossier_id, dossier = _resolve_write_dossier(
        args,
        required=False,
        advice=(
            " N'omettez pas dossier_id pour contourner cette erreur : une "
            "note sans dossier va dans « Général »."
        ),
    )

    title = _clean_note_text((args.get("title") or "").strip(), "title")
    body = _clean_note_text((args.get("content") or "").strip(), "content")
    category = args.get("category") or "recherche"

    stamp = f"*Note rédigée par Claude le {format_date_fr(_today_mtl())}*"
    content = f"{stamp}\n\n{body}"
    # Post-condition on the EXACT string that will be stored. Checking the
    # parts is not enough: TAG_RE's `[^<>]` body matches across newlines, so
    # a join can create a match that neither half contained.
    if not _survives_storage(content, note_model.CONTENT_MAX_LENGTH):
        raise ToolArgumentError(
            "Le contenu assemblé ne peut pas être enregistré intact. "
            + _CHEVRON_ADVICE
        )

    # EXPLICIT whitelist — never `**args`. models/note.create_note used to
    # honour a caller-supplied `id` and set() the whole document, so a stray
    # `id` overwrote an existing note outright; it discards `id` and
    # `vjournal_uid` since lot 1a (only the DAV create's `dav_id` keyword
    # names a document), and this whitelist stays as the belt. `created_at`
    # is still passthrough and would corrupt the VJOURNAL (a non-datetime
    # created_at drops CREATED, the documented jtx Board NOT-NULL crash).
    data = {
        "dossier_id": dossier_id,
        "dossier_file_number": dossier.get("file_number", ""),
        "dossier_title": dossier.get("title", ""),
        "title": title,
        "content": content,
        "category": category,
        "pinned": False,
    }
    note, errors = note_model.create_note(data)
    _raise_if_outcome_uncertain(errors, reread="list_notes")
    if errors:
        raise ToolArgumentError("; ".join(errors))
    return _write_result(note, created=True, dossier=dossier)


# ── 19. append_to_note (WRITE) ──────────────────────────────────────────

def append_to_note(args: dict) -> dict:
    return run_write(
        "append_to_note", args, lambda: _append_to_note_impl(args)
    )


def _append_to_note_impl(args: dict) -> dict:
    note_id = (args.get("note_id") or "").strip()
    existing = _read_for_write(note_model.get_note_strict, note_id,
                               unreadable=_NOTE_UNREADABLE)
    if existing is None:
        raise ToolArgumentError(
            f"Note introuvable : {note_id}. Utilisez list_notes pour obtenir "
            "un note_id valide."
        )
    # The « Théorie de la cause » is written through edit_analyse ONLY: an
    # append at the END of the note would land after bloc H — outside every
    # bloc, where the eight-heading structure the lawyer works in cannot
    # place it. edit_analyse's append mode completes ONE bloc instead.
    # Message describes, never quotes (Cloud Trace).
    if existing.get("is_analyse"):
        raise ToolArgumentError(
            "Cette note est la théorie de la cause du dossier : elle ne se "
            "complète pas à la fin. Utilisez edit_analyse (mode « append » "
            "pour compléter un bloc, « replace » pour le réécrire). Rien n'a "
            "été modifié."
        )

    addition = _clean_note_text((args.get("content") or "").strip(), "content")
    stamp = f"*Ajouté par Claude le {format_date_fr(_today_mtl())}*"
    block = f"{_PROVENANCE_SEPARATOR}{stamp}\n\n{addition}"

    current = existing.get("content", "") or ""
    combined = current + block

    # Length FIRST: `_survives_storage` calls sanitize, which also truncates
    # at the cap, so an over-long note would otherwise trip the chevron
    # guard below and report the wrong reason.
    projected = len(combined)
    # Refuse BEFORE writing. security.sanitize truncates at
    # CONTENT_MAX_LENGTH with no exception and no flag, and update_note
    # then set()s the truncated document — the tail of the note would be
    # permanently lost behind a success envelope.
    if projected > note_model.CONTENT_MAX_LENGTH:
        raise ToolArgumentError(
            f"La note est trop longue : {len(current)} caractères déjà "
            f"enregistrés, plafond {note_model.CONTENT_MAX_LENGTH}. L'ajout de "
            f"{len(block)} caractères la dépasserait. Créez une nouvelle note "
            "avec create_note plutôt que de tronquer celle-ci."
        )

    # THE join guard. `_clean_note_text` cleared the addition in isolation,
    # but `update_note` sanitizes `current + block` as one string, and
    # TAG_RE (`<[^<>]*>`) matches across newlines. An unpaired « < » already
    # sitting in the note (legal for every other write path — the web form
    # and DAV PUT both accept it) plus any « > » in the addition — a
    # Markdown blockquote is the obvious one — makes the regex span the
    # join and delete the tail of the lawyer's note, the separator, and the
    # provenance stamp. Silently, behind an "appended: true" envelope.
    if not _survives_storage(combined, note_model.CONTENT_MAX_LENGTH):
        raise ToolArgumentError(
            "Ajout refusé : combinés, la note existante et votre texte "
            "contiennent une paire de chevrons qui ferait disparaître du "
            "contenu déjà enregistré (un « < » non fermé dans la note, suivi "
            "d'un « > » dans l'ajout — une citation Markdown « > » suffit). "
            "Relisez la note avec get_note, signalez le chevron à "
            "l'utilisateur, ou créez plutôt une nouvelle note avec "
            "create_note. Rien n'a été modifié."
        )

    dossier_id = existing.get("dossier_id", "")
    dossier = (
        dossier_model.get_dossier(dossier_id) if dossier_id else _general_scope()
    )
    # Whitelist of exactly one field: a stray dossier_id in the update would
    # move the note between dossiers — and between DAV collections, leaving
    # the origin collection un-bumped.
    #
    # Compare-and-set against the note this handler READ (plan rule 3):
    # `combined` is that read plus the block, and update_note sets the
    # whole content — so an edit landing in between (the phone, another
    # tab, a parallel append) used to be ERASED under a success envelope.
    # It is now refused, and nothing is written.
    note, errors = note_model.update_note(
        note_id, {"content": combined},
        expected_etag=concurrency.etag_of(existing),
    )
    _raise_if_stale(
        errors, tool="append_to_note", subject="Cette note a été modifiée",
        reread=lambda: note_model.get_note(note_id), readers=("get_note",),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))
    result = _write_result(note, created=False, dossier=dossier)
    result["appended_chars"] = len(block)
    return result


# ════════════════════════════════════════════════════════════════════════
# WP16 — the four entity creators (create-only, never modify, never delete)
# ════════════════════════════════════════════════════════════════════════

# task/hearing _sanitize_data caps EVERY string at 2000 characters — a far
# lower ceiling than notes' 100k, and the same silent-truncation class the
# note pre-checks exist for.
_ENTITY_FIELD_MAX = 2000
# models/dossier sanitizes `sommaire` at 5000, everything else at 2000.
_SOMMAIRE_MAX = 5000


def _clean_entity_text(
    raw: str, field: str, limit: Optional[int] = None
) -> str:
    """Length-then-chevron refusal at a field's REAL storage ceiling.

    *limit* exists because the ceiling is not uniform: ``models/dossier``
    sanitizes ``sommaire`` at 5000 and everything else at 2000. Refusing a
    3000-character sommaire « because it exceeds 2000 » would be a refusal
    naming a limit that does not apply to it.
    """
    ceiling = _ENTITY_FIELD_MAX if limit is None else limit
    value = (raw or "").strip()
    if len(value) > ceiling:
        raise ToolArgumentError(
            f"« {field} » dépasse {ceiling} caractères — il serait "
            "tronqué silencieusement à l'enregistrement. Raccourcissez, ou "
            "mettez le détail dans une note (create_note)."
        )
    if not _survives_storage(value, ceiling):
        raise ToolArgumentError(
            f"« {field} » contient du texte entre chevrons qui serait "
            f"supprimé à l'enregistrement. {_CHEVRON_ADVICE}"
        )
    return value


def _resolve_write_dossier(
    args: dict, *, required: bool, advice: str = ""
) -> tuple[str, dict]:
    """Resolve the write target dossier; refuse an unknown id, never
    downgrade (the create_note rule). ``required=False`` allows the
    « Général » fallback for agenda entities; ``advice`` appends a
    tool-specific sentence to the « introuvable » refusal (create_note's
    « n'omettez pas… » warning).

    Read STRICTLY since the fixes of lot 4 (:func:`_read_dossier_strict`):
    through the fail-open ``get_dossier`` a Firestore blip answered
    « Dossier introuvable » — for every creator, the billing moves,
    complete_dossier, the two registers — and sent the caller hunting
    for a dossier that exists, or, worse, reaching for create_dossier.
    A read failure now refuses « Le dossier n'a pas pu être lu —
    réessayez. » (reason ``read_unavailable``), nothing written."""
    dossier_id = (args.get("dossier_id") or "").strip()
    if dossier_id:
        return dossier_id, _read_dossier_strict(dossier_id, advice=advice)
    if required:
        raise ToolArgumentError(
            "dossier_id est requis pour cette écriture — utilisez "
            "list_dossiers pour le trouver."
        )
    return "", _general_scope()


def _write_date(args: dict, key: str, *, required: bool) -> Optional[datetime]:
    """A YYYY-MM-DD argument as a date-only midnight-UTC datetime."""
    raw = (args.get(key) or "").strip()
    if not raw:
        if required:
            raise ToolArgumentError(f"`{key}` est requis (AAAA-MM-JJ).")
        return None
    d = _parse_iso_date(raw, key)
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def _resolve_phase_pair(args: dict) -> tuple[str, str]:
    """The optional Phase O pair, with the schema-documented ergonomics.

    Unknown codes never reach here (schema enums). ``sous_phase`` alone
    derives its parent from the prefix; a phase alone imputes to its ``-00``;
    a contradictory pair is refused in French BEFORE anything is written.
    Both omitted → ``("", "")`` = non renseignée.
    """
    phase, sous = phases.resolve_pair(
        args.get("phase") or "", args.get("sous_phase") or ""
    )
    if phase and sous and phases.phase_of(sous) != phase:
        raise ToolArgumentError(
            f"La sous-phase « {sous} » n'appartient pas à la phase "
            f"« {phase} ». Corrigez le couple ou omettez `phase` pour "
            "qu'elle soit déduite du préfixe."
        )
    return phase, sous


# « The caller did not say where the record was before this write » — the
# default of _entity_write_result's previous_dossier_id, distinct from None
# and "" (a record that WAS in « Général »).
_UNCHANGED: Any = object()


def _entity_write_result(
    entity_type: str,
    entity: dict,
    *,
    dossier: Optional[dict],
    dav_exposed: bool,
    verb: str = "created",
    created: bool = True,
    wrote: bool = True,
    previous_dossier_id: Any = _UNCHANGED,
) -> dict:
    """Success payload for the WP16 creators and WP17 recorders.

    DAV-exposed entities (task, hearing) carry ctag_bumped/dav_synced with
    the exact semantics of the note tools; time entries, expenses and
    dossier-array additions are not DAV-exposed and deliberately do NOT
    fake those keys.

    ``wrote=False`` means the call reached a NO-OP — ``complete_task`` on
    a task already in the requested state, and since lot 1b every agenda
    edit whose values are all already stored (``update_task``,
    ``update_note``, ``reopen_task``, ``update_hearing``, the protocol
    tools, an ``edit_analyse`` that changes nothing). Nothing
    was stored, so nothing must sync: bumping a CTag there would tell
    DavX5 to re-fetch a collection that did not change, and the two DAV
    warnings would describe a write that never happened. This carried on
    ``dry_run`` until 2026-08-27, which is why removing the preview would
    have silently started bumping on a no-op — the parameter was doing
    two unrelated jobs under one name. It has its own name now.

    A no-op still EMITS ``ctag_bumped``/``dav_synced`` (both false) on a
    DAV-exposed entity. The declared outputSchema REQUIRES them, so
    skipping the whole block instead of skipping only the bump would ship
    a payload a strict client rejects with nothing said on our side —
    exactly what ``tests/test_mcp_output_schemas.py`` exists to catch, and
    what it did catch the day ``wrote`` replaced ``dry_run`` here.

    *previous_dossier_id* — where the record was BEFORE this write — is for
    a write that can MOVE a DAV-exposed record to another dossier (lot
    1b's movers: ``update_task``, ``update_note``, ``update_hearing``).
    Passed, the resync is the full
    relocation (:func:`_dav_resync`) and the payload gains
    ``previous_collection_cleared``: ``false`` only when the record moved
    and the OLD collection could not be told it left — a stale copy may
    then stay on the phone in the old dossier. A tool that passes it must
    declare the key (``output_schemas._entity_write_result(…,
    relocates=True)``); a tool that does not never emits it, and
    ``tests/test_mcp_dav_resync.py`` derives the pairing.
    """
    payload: dict[str, Any] = {
        verb: True,
        "entity_type": entity_type,
        "entity": entity,
        "warnings": [],
    }
    relocating = previous_dossier_id is not _UNCHANGED
    if dav_exposed:
        old_cleared = True
        if not wrote:
            bumped = False
        elif relocating:
            bumped, old_cleared = _dav_resync(
                entity.get("id", ""),
                old_dossier_id=previous_dossier_id,
                new_dossier_id=entity.get("dossier_id") or "",
                created=created,
            )
        else:
            bumped = _bump_note_ctag(
                entity.get("dossier_id") or "", entity.get("id", ""),
                created=created,
            )
        status = dossier.get("status", "") if dossier is not None else None
        dav_visible = status is None or status in ACTIVE_DOSSIER_STATUSES
        payload["ctag_bumped"] = bumped
        payload["dav_synced"] = bumped and dav_visible
        if relocating:
            payload["previous_collection_cleared"] = old_cleared
        if wrote and not bumped:
            payload["warnings"].append(
                "L'écriture est enregistrée, mais la synchronisation DavX5 "
                "n'a pas pu être déclenchée. Elle apparaîtra sur l'appareil "
                "au prochain changement dans ce dossier. Ne pas réessayer."
            )
        if wrote and not old_cleared:
            payload["warnings"].append(
                "L'écriture est enregistrée, mais l'ancien dossier n'a pas "
                "pu être informé du déplacement : une copie périmée peut "
                "rester sur le téléphone dans l'ancien dossier. Ne pas "
                "réessayer."
            )
        if wrote and not dav_visible:
            payload["warnings"].append(
                f"Le dossier est « {status} » : l'entrée est enregistrée et "
                "visible dans l'application, mais les dossiers fermés ou "
                "archivés ne sont pas exposés à DavX5 — elle n'apparaîtra "
                "pas sur le téléphone."
            )
    return payload


# ── 34. get_reference_vocabulary (read) ─────────────────────────────────
# Les vocabulaires que les modèles VALIDENT mais n'énumèrent jamais dans
# leurs refus : « Domaine invalide. » ne dit pas quels domaines existent, et
# rien parmi les outils de lecture n'exposait la taxonomie. Sans cette
# fenêtre, la colonne « classification » du tableur ne pouvait qu'être
# devinée — puis refusée. Toutes les sources sont des modules PURS ou des
# tables en mémoire : aucune lecture Firestore, aucun littéral recopié.

_VOCAB_CAP = 200


def _vocab_domaines() -> list[dict]:
    return [
        {"code": code, "label": taxonomie.DOMAINE_LABELS.get(code, ""), "note": ""}
        for code in taxonomie.VALID_DOMAINES
        if code
    ]


def _vocab_actions(domaine: str) -> list[dict]:
    if domaine:
        actions = taxonomie.actions_for(domaine)
    else:
        actions = tuple(taxonomie.ACTIONS.values())
    return [
        {
            "code": a.code,
            "label": a.libelle,
            # Le délai est INDICATIF et le dit : la taxonomie suggère, elle
            # ne fixe jamais. « » là où la source ne porte pas de période
            # propre est une valeur voulue, pas une lacune.
            "note": a.delai or "",
        }
        for a in actions
    ]


def _vocab_prescription_types() -> list[dict]:
    from utils.recours import PRESCRIPTION_LABELS

    return [
        {"code": code, "label": label, "note": ""}
        for code, label in PRESCRIPTION_LABELS.items()
        if code
    ]


def _vocab_forums() -> list[dict]:
    rows: list[dict] = []
    for category, label, forums in reference.forums_by_category():
        for f in forums:
            rows.append(
                {"code": f.get("forum_key", ""), "label": f.get("name", ""),
                 "note": label}
            )
    return rows


def _vocab_districts() -> list[dict]:
    return [
        {"code": d, "label": d, "note": ""}
        for d in dossier_model.VALID_DISTRICTS
        if d
    ]


def _vocab_phases() -> list[dict]:
    rows: list[dict] = []
    for code in phases.VALID_PHASES:
        if not code:
            continue
        rows.append({
            "code": code,
            "label": phases.PHASE_LABELS.get(code, ""),
            "note": "phase",
        })
        for sc in phases.sous_codes_for(code):
            rows.append({
                "code": sc.code, "label": sc.libelle, "note": f"sous-code de {code}",
            })
    return rows


# ── Les vocabulaires de l'ANALYSE documentaire ──────────────────────────
#
# Ils manquaient. Les 42 sous-natures, les 7 privilèges et les 14 codes de
# preuve n'existaient pour un appelant que comme énums NUES du schéma de
# `record_document_analysis` : sans libellé, sans ancrage légal, sans
# niveau, et sans la `reserve` que `analyse_taxonomies` désigne pourtant
# comme « le texte que l'INTERFACE doit rendre à côté du code ».
#
# La compétence collée les porte, et c'est la voie normale — mais elle est
# du texte STATIQUE dans un Skill, que rien ne relie au code et dont aucun
# test ne détecte la dérive. Ces quatre `kind` sont l'assurance : la table
# elle-même, atteignable au moment où le modèle en a besoin.
#
# Tout tient dans le contrat existant `{code, label, note}` — l'information
# se replie dans `note` plutôt que d'élargir un schéma de sortie que 53
# outils partagent. Dérivé, jamais recopié.


def _vocab_sous_natures() -> list[dict]:
    from utils import analyse_taxonomies as tax

    return [
        {
            "code": code,
            "label": e.libelle,
            "note": " · ".join(
                p for p in (e.nature, e.famille.lower(), e.ancrage) if p
            ),
        }
        for code, e in tax.SOUS_NATURES.items()
    ]


def _vocab_privileges() -> list[dict]:
    """Le vocabulaire le plus conséquent : il porte le NIVEAU.

    La règle asymétrique du domaine vit ici — sous-estimer une protection
    est un manquement (art. 60.4 du Code des professions), la surestimer
    fait perdre du temps. La `reserve` entre donc dans la note : elle dit
    ce qu'un code ne garantit PAS, et la taire serait pire que l'omettre.
    """
    from utils import analyse_taxonomies as tax

    lignes = []
    for code, p in tax.PRIVILEGES.items():
        bouts = [f"niveau {p.niveau}"]
        if p.fondement:
            bouts.append(p.fondement)
        if p.implique:
            bouts.append("entraîne " + ", ".join(p.implique))
        if p.reserve:
            bouts.append("RÉSERVE : " + p.reserve)
        lignes.append({
            "code": code,
            "label": p.portee or code,
            "note": " · ".join(bouts),
        })
    return lignes


def _vocab_moyens_preuve() -> list[dict]:
    from utils import analyse_taxonomies as tax

    return [
        {"code": code, "label": libelle, "note": ancrage}
        for code, (libelle, ancrage) in tax.MOYENS_PREUVE.items()
    ]


def _vocab_qualifications_ecrit() -> list[dict]:
    from utils import analyse_taxonomies as tax

    return [
        {
            "code": code,
            "label": libelle,
            # La règle d'axe de l'Annexe C, portée par chaque ligne : sans
            # elle, un appelant apprend le refus par l'échec.
            "note": " · ".join(
                p for p in (ancrage, "exige moyen_preuve = ECRIT"
                            if code != "NON_DETERMINE" else "") if p
            ),
        }
        for code, (libelle, ancrage) in tax.QUALIFICATIONS_ECRIT.items()
    ]


_VOCABULARIES = {
    "domaines": _vocab_domaines,
    "prescription_types": _vocab_prescription_types,
    "forums": _vocab_forums,
    "districts": _vocab_districts,
    "phases": _vocab_phases,
    "sous_natures": _vocab_sous_natures,
    "privileges": _vocab_privileges,
    "moyens_preuve": _vocab_moyens_preuve,
    "qualifications_ecrit": _vocab_qualifications_ecrit,
}


def get_reference_vocabulary(args: dict) -> dict:
    kind = args.get("kind") or ""
    domaine = (args.get("domaine") or "").strip()
    if domaine and kind != "actions":
        raise ToolArgumentError(
            "`domaine` ne filtre que `kind: \"actions\"`."
        )
    if kind == "actions":
        if domaine and domaine not in taxonomie.VALID_DOMAINES:
            raise ToolArgumentError(
                f"Domaine inconnu : « {domaine} ». Appelez d'abord "
                "get_reference_vocabulary(kind=\"domaines\")."
            )
        rows = _vocab_actions(domaine)
    else:
        builder = _VOCABULARIES.get(kind)
        if builder is None:
            raise ToolArgumentError(f"Vocabulaire inconnu : « {kind} ».")
        rows = builder()

    truncated = len(rows) > _VOCAB_CAP
    return {
        "kind": kind,
        "domaine": domaine,
        "items": rows[:_VOCAB_CAP],
        "count": len(rows[:_VOCAB_CAP]),
        "truncated": truncated,
    }


# ── 35. find_imported (read) ────────────────────────────────────────────

_LEGACY_COLLECTIONS = (
    ("partie", "parties"),
    ("dossier", "dossiers"),
    ("time_entry", "timeentries"),
    ("expense", "expenses"),
    ("invoice", "invoices"),
)


def _legacy_label(entity_type: str, doc: dict) -> str:
    if entity_type == "partie":
        return partie_model.display_name(doc)
    if entity_type == "dossier":
        return f"{doc.get('file_number', '')} {doc.get('title', '')}".strip()
    if entity_type == "invoice":
        return doc.get("invoice_number", "")
    return doc.get("description", "")


def find_imported(args: dict) -> dict:
    """Retrouve ce qu'une reprise a déjà écrit, par son identifiant d'origine.

    La protection anti-doublon DURABLE : la clé d'idempotence expire en 24 h
    et une reprise s'étale sur des jours. Fail CLOSED — la question posée est
    « dois-je créer ? », et le connecteur ne peut rien supprimer.
    """
    from models import find_by_legacy_ref

    legacy_ref = (args.get("legacy_ref") or "").strip()
    if not legacy_ref:
        raise ToolArgumentError("`legacy_ref` est requis.")
    wanted_type = (args.get("entity_type") or "").strip()

    matches: list[dict] = []
    for entity_type, collection in _LEGACY_COLLECTIONS:
        if wanted_type and entity_type != wanted_type:
            continue
        for doc in find_by_legacy_ref(collection, legacy_ref):
            matches.append({
                "entity_type": entity_type,
                "id": doc.get("id", ""),
                "label": _legacy_label(entity_type, doc),
                "dossier_id": doc.get("dossier_id") or None,
            })
    return {"legacy_ref": legacy_ref, "matches": matches, "count": len(matches)}


# ── Lot Q — helpers partagés par les écritures de reprise ───────────────


def _supplied(args: dict, keys) -> dict:
    """Les seules clés que l'appelant a RÉELLEMENT fournies.

    Par PRÉSENCE, jamais ``args.get(k, defaut)``. Sur un modèle qui écrit le
    document entier (``{**existing, **data}`` puis ``set()``), injecter un
    défaut n'est pas une commodité : c'est une SUPPRESSION. La ligne la plus
    dangereuse de la famille serait ``args.get("billable", True)`` — elle
    refacturerait en silence une entrée délibérément non facturable.
    """
    return {k: args[k] for k in keys if k in args}


def _clean_partie_text(value, field: str) -> str:
    """Un champ de contact, nettoyé au plafond des entités (2000)."""
    return _clean_entity_text(str(value if value is not None else ""), field)


_ADDRESS_KEYS = ("street", "unit", "city", "province", "postal_code", "country")
# Un bloc partiel est refusé sur ces quatre-là ; « unit » et « postal_code »
# peuvent légitimement rester vides.
_ADDRESS_REQUIRED = ("street", "city", "province", "country")


def _require_address_bloc(args: dict, prefix: str) -> dict:
    """Les six clés d'un bloc d'adresse, ou aucune.

    ``models/partie._normalize`` appelle ``utils/validators.apply_address_
    defaults``, qui écrit Canada / Québec / Montréal DANS le dictionnaire de
    l'appelant dès qu'une rue est présente et que ces clés sont vides ; et
    ``update_partie`` fusionne ``{**existing, **data}``. Un contact torontois
    envoyé avec une rue et sans ville est donc silencieusement DÉMÉNAGÉ — sur
    une facture que le client recevra.

    La règle est délibérément plus grossière que la logique de l'injecteur :
    elle reste correcte si cette logique change.
    """
    keys = [f"{prefix}_{k}" for k in _ADDRESS_KEYS]
    present = [k for k in keys if k in args]
    if not present:
        return {}
    # Every one of the six must be PRESENT, not merely non-empty. The block
    # is written whole, so a key the caller omitted would go out as "" and
    # ERASE the stored value on a correction — losing an apartment number or
    # a postal code from the address a client is billed at. `unit` and
    # `postal_code` may be sent empty; they may not be left unsaid.
    absent = [k for k in keys if k not in args]
    if absent:
        raise ToolArgumentError(
            f"Une adresse se fournit en BLOC : {', '.join(keys)}. "
            f"Clé(s) absente(s) : {', '.join(absent)}. Envoyez les six — "
            "« unit » et « postal_code » peuvent valoir une chaîne vide, mais "
            "les omettre les effacerait, et un bloc partiel ferait remplacer "
            "les champs omis par les défauts Montréal / Québec / Canada."
        )
    blank = [
        f"{prefix}_{k}" for k in _ADDRESS_REQUIRED
        if not (args.get(f"{prefix}_{k}") or "").strip()
    ]
    if blank:
        raise ToolArgumentError(
            f"Une adresse se fournit en BLOC : {', '.join(keys)}. "
            f"Vide(s) : {', '.join(blank)}. Un bloc partiel ferait remplacer "
            "les champs omis par les défauts Montréal / Québec / Canada — le "
            "contact changerait de ville en silence."
        )
    return {k: _clean_partie_text(args.get(k, ""), k) for k in keys}


def _bump_parties_ctag(doc: dict) -> bool:
    """Le carnet d'adresses après l'écriture du contact *doc* ; rend son
    succès.

    Les parties sont exposées en CardDAV et ``models/partie.py`` ne touche
    JAMAIS le carnet — l'appelant passe par ``services/carnet.py``, la porte
    unique, qui bumpe le CTag ET retire du téléphone un contact qu'il ne
    porte pas (un fournisseur), ou l'y remet. Sans elle, le contact est en
    base, visible dans l'application, et le téléphone est faux : rien
    n'échoue.

    Avale sa propre panne, pour la raison de ``_bump_note_ctag`` : le contact
    est DÉJÀ écrit, et laisser l'exception filer jusqu'au ``except Exception``
    de ``endpoint._tools_call`` rapporterait une écriture commise comme un
    échec — le modèle réessaierait et créerait un doublon.
    """
    try:
        carnet.apres_ecriture_contact(doc)
        return True
    except Exception:
        from utils.logging_setup import log_unexpected

        log_unexpected("mcp partie write: ctag bump failed")
        return False


def _derive_court_metadata(court_file_number: str) -> dict:
    """The judicial metadata a Québec court file number carries.

    Extracted verbatim from ``complete_dossier`` so the three dossier write
    paths derive it identically: a dossier citing a number its own cards
    cannot explain is exactly what the web form's parse step exists to
    prevent.
    """
    parsed = reference.parse_court_file_number(court_file_number)
    greffe = parsed.get("greffe") or {}
    juridiction = parsed.get("juridiction") or {}
    forum = parsed.get("forum") or {}
    return {
        "greffe_number": parsed.get("greffe_number") or "",
        "juridiction_number": parsed.get("juridiction_number") or "",
        "tribunal": juridiction.get("tribunal") or forum.get("name") or "",
        "competence": juridiction.get("competence") or "",
        "palais_de_justice": greffe.get("palais_de_justice") or "",
        "district_judiciaire": greffe.get("district_judiciaire") or "",
        "is_administrative_tribunal": bool(parsed.get("is_administrative")),
    }


def _resolve_party_entries(raw: Any, label: str) -> list[dict]:
    """Canonical party entries, every id RESOLVED server-side.

    Two reasons this cannot be a pass-through. First
    ``dossier._rebuild_party_mirrors`` subscripts ``c["id"]`` RAW, so an entry
    without an id raises an uncaught KeyError inside the model — an HTTP 500,
    not a validation error, and ``_validate`` never checks for the key.
    Second, ``name`` and ``avocat_name`` are SNAPSHOTS the caller must not be
    able to falsify: they are what a generated procedure cites.

    Junk roles are REFUSED, where the web route drops them silently — a
    connector that quietly discards half a party's roles reports a success
    that is not one.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ToolArgumentError(f"`{label}` doit être une liste.")
    entries: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ToolArgumentError(f"`{label}[{index}]` doit être un objet.")
        pid = (item.get("partie_id") or "").strip()
        if not pid:
            raise ToolArgumentError(
                f"`{label}[{index}].partie_id` est requis."
            )
        if pid in seen:
            raise ToolArgumentError(
                f"La partie {pid} figure deux fois dans `{label}`."
            )
        seen.add(pid)
        partie = _read_for_write(partie_model.get_partie_strict, pid,
                                 unreadable=_PARTIE_UNREADABLE)
        if partie is None:
            raise ToolArgumentError(
                f"Contact introuvable : {pid} ({label}[{index}]). Créez-le "
                "avec create_partie, ou utilisez list_parties pour obtenir un "
                "partie_id valide."
            )
        roles = item.get("roles") or []
        if not isinstance(roles, list):
            raise ToolArgumentError(f"`{label}[{index}].roles` doit être une liste.")
        unknown = [r for r in roles if r not in dossier_model.PARTY_ROLES]
        if unknown:
            raise ToolArgumentError(
                f"Rôle de partie inconnu dans `{label}[{index}]` : "
                + ", ".join(str(r) for r in unknown)
            )
        avocat_id = (item.get("avocat_partie_id") or "").strip()
        avocat_name = ""
        if avocat_id:
            if avocat_id == pid:
                raise ToolArgumentError(
                    "Une partie ne peut pas être son propre avocat."
                )
            avocat = _read_for_write(partie_model.get_partie_strict, avocat_id,
                                     unreadable=_PARTIE_UNREADABLE)
            if avocat is None:
                raise ToolArgumentError(
                    f"Avocat introuvable : {avocat_id} ({label}[{index}])."
                )
            avocat_name = partie_model.display_name(avocat)
        entries.append({
            "id": pid,
            "name": partie_model.display_name(partie),
            "roles": list(roles),
            "avocat_id": avocat_id,
            "avocat_name": avocat_name,
        })
    return entries


def _dossier_field_updates(args: dict, *, allow_clear: bool = False) -> dict:
    """The shared classification/financial block, coerced, BY PRESENCE.

    *allow_clear* separates the two tools that share this block.
    ``complete_dossier`` FILLS what is empty, so an empty value is nothing to
    do and is skipped. ``update_dossier`` REPLACES what it names, so an empty
    string must actually clear a text field — and for a field it cannot
    safely clear (a date, an amount, whose empty form is None or a derived
    value) it REFUSES, rather than returning « updated: true » having quietly
    done nothing to it.
    """
    out: dict[str, Any] = {}
    for field, kind in _COMPLETABLE_FIELDS.items():
        if field not in args:
            continue
        if args[field] in (None, ""):
            if not allow_clear:
                continue
            if kind != "str":
                raise ToolArgumentError(
                    f"`{field}` ne peut pas être vidé par le connecteur : sa "
                    "forme vide est une valeur nulle ou dérivée, pas une "
                    "chaîne. Corrigez-le dans l'application, ou fournissez "
                    "une vraie valeur."
                )
            out[field] = ""
            continue
        out[field] = _coerce_completable(
            field, kind, args[field],
            allow_zero=field in _ZERO_MEANINGFUL,
            limit=_SOMMAIRE_MAX if field == "sommaire" else None,
        )
    for field in ("prescription_notes",):
        if field in args:
            out[field] = _clean_entity_text(str(args[field] or ""), field)
    return out


def _forum_warnings(before: dict, after: dict) -> list[str]:
    """What ``normalize_forum`` silently discarded, said out loud.

    It clears ``district_judiciaire`` for an administrative or federal forum
    and FORCES ``court_file_number`` to « Préjudiciaire » before any
    proceedings — both correct, both invisible. The same disclosure shape the
    recomputed prescription date already gets.
    """
    warnings: list[str] = []
    if before.get("district_judiciaire") and not after.get("district_judiciaire"):
        warnings.append(
            "Le district judiciaire fourni a été écarté : il ne s'applique "
            f"pas à un forum « {after.get('forum_type', '')} »."
        )
    if (
        before.get("court_file_number")
        and after.get("court_file_number") != before.get("court_file_number")
    ):
        warnings.append(
            "Le numéro de cour a été remplacé par "
            f"« {after.get('court_file_number', '')} » : un dossier "
            "préjudiciaire n'en porte pas d'autre tant que rien n'est déposé."
        )
    return warnings


def _dossier_entity(doc: dict) -> dict:
    """A dossier write's entity snapshot — shared by every dossier writer
    (lot 4b's refresh of a dossier's names reports it alone)."""
    return {
        "id": doc.get("id", ""),
        "dossier_id": doc.get("id", ""),
        "file_number": doc.get("file_number", ""),
        "label": doc.get("title", ""),
        "status": doc.get("status", ""),
        "legacy_ref": doc.get("legacy_ref", ""),
        # The etag the model just wrote: the next update_dossier presents
        # it.
        "etag": concurrency.etag_of(doc),
    }


def _dossier_write_result(
    doc: dict, *, verb: str, warnings: list[str]
) -> dict:
    """Success payload of a dossier write.

    NO ctag keys: dossiers are not a DAV collection, and faking a sync that
    does not exist is the failure the note tools' warning text exists to
    avoid. A dossier created « fermé » simply is never advertised — there was
    never a collection to drain, which is why create may set a status and
    update may not.
    """
    derived = dossier_model.derive_prescription(doc)
    payload: dict[str, Any] = {
        verb: True,
        "entity_type": "dossier",
        "entity": _dossier_entity(doc),
        "prescription_date": date_str(_as_utc(doc.get("prescription_date"))),
        "prescription_status": derived["status"],
        "warnings": list(warnings),
    }
    return payload


def _clean_hours(raw: Any) -> float:
    """Hours at TWO decimals — the quarter-hour a legacy practice billed in.

    ``round(hours, 1)`` was silent corruption: ``round(0.25, 1) == 0.2``, so a
    0.25 h line at 300 $/h stored 60,00 $ where the paper invoice printed
    75,00 $ — and the invoice then failed its own reconciliation by a gap the
    caller could not close. Anything finer than two decimals is REFUSED, at
    the entry where the data is, rather than rounded and discovered three
    calls later at the invoice. (The subset validator has no ``multipleOf``,
    so this must be a handler check.)
    """
    try:
        hours = float(raw or 0)
    except (TypeError, ValueError):
        raise ToolArgumentError("`hours` doit être un nombre.")
    if hours <= 0:
        raise ToolArgumentError("`hours` doit être positif.")
    rounded = round(hours, 2)
    if abs(rounded - hours) > 1e-9:
        raise ToolArgumentError(
            f"`hours` : {hours} porte plus de deux décimales. Arrondir ici "
            "changerait le montant facturé — donnez la valeur au centième "
            "(0,25 pour un quart d'heure)."
        )
    return rounded


def _optional_phase_pair(args: dict) -> Optional[tuple[str, str]]:
    """The phase pair ONLY when the caller named one; ``None`` otherwise.

    ``_resolve_phase_pair({})`` returns ``("", "")``, and the models write the
    whole document — so writing that pair on an edit that never mentioned a
    phase would ERASE a stored classification. When either key IS present,
    BOTH are written: the models only call ``apply_sous_phase_default``, which
    imputes but never REPAIRS (``models.task`` has a repair path, time entries
    and expenses do not), so a phase-only retag against a foreign stored
    sub-code would be rejected by ``_validate``.
    """
    if "phase" not in args and "sous_phase" not in args:
        return None
    return _resolve_phase_pair(args)


def _stale_message(
    tool: str, subject: str, current: Optional[dict], *, bulk: bool = False,
    readers: Optional[tuple[str, ...]] = None,
) -> str:
    """The French refusal of an outdated edit — naming WHEN, never WHAT.

    The time of the last write is named (it tells the caller its read is
    old, and by how much); the path of that write is NOT: a maintenance
    script regenerates an etag without stamping ``updated_via``, so naming
    the via could name the wrong writer. Content is never quoted. The
    readers named are the tool's own ``"etag_readers"`` declaration — the
    same ones its ``expected_etag`` description names.

    The remedy names « l'enregistrement », never a pronoun: the subjects
    differ in gender (« Ce contact », « Cette entrée de temps »), and a
    « Relisez-le » after a feminine subject is a French error on a text
    the caller reads. *bulk* is the per-row reason of a batch
    reclassification: a batch item accepts no ``expected_etag`` (its schema
    refuses one), so telling that caller to « redo it with the current
    etag » would send it straight into a schema refusal — the remedy there
    is to re-read the row and send it again.

    A tool that accepts NO ``expected_etag`` at all (``append_to_note``,
    ``complete_task``, the three dossier recorders) still compare-and-sets
    against its own read (plan rule 3); its remedy is « re-read, then send
    the call again » — never « with its current etag », an argument its
    schema refuses — and it names its *readers* explicitly, since it
    declares no ``"etag_readers"``.
    """
    when = iso_mtl(_as_utc((current or {}).get("updated_at")))
    last = f" (dernière écriture : {when})" if when else ""
    named = readers if readers is not None else (
        TOOLS[tool].get("etag_readers") or ())
    reread = f" ({' ou '.join(named)})" if named else ""
    accepts_etag = TOOLS[tool].get("concurrency") in (
        CONCURRENCY_OPTIONAL, CONCURRENCY_REQUIRED)
    if not bulk and not accepts_etag:
        return (
            f"{subject} depuis la lecture qui fondait cet appel{last}. "
            f"Rien n'a été écrit. Relisez l'enregistrement{reread}, puis "
            "renvoyez l'appel : il partira de la version actuelle."
        )
    if bulk:
        return (
            f"{subject} pendant le traitement du lot{last}. Cette ligne n'a "
            f"pas été écrite : relisez l'enregistrement{reread}, puis "
            "renvoyez la ligne dans un nouvel appel."
        )
    return (
        f"{subject} depuis votre lecture{last}. Rien n'a été écrit. "
        f"Relisez l'enregistrement{reread} et refaites la modification "
        "avec son etag actuel."
    )


def _stale_refusal(
    tool: str, subject: str, current: Optional[dict],
    readers: Optional[tuple[str, ...]] = None,
) -> ToolArgumentError:
    # A LITERAL reason code, as every refusal's (test_mcp_jsonrpc sweeps it
    # and requires it documented under `mcp_write_refused`).
    return ToolArgumentError(
        _stale_message(tool, subject, current, readers=readers),
        reason="stale_etag",
    )


def _expected_etag(
    args: dict, existing: dict, *, tool: str, subject: str
) -> str:
    """The etag the model must commit against (plan rule 3).

    * The caller named one: it must still be the stored one, or the call is
      refused HERE — before any domain guard or payload work, because the
      useful answer to an outdated view is « re-read », not the first field
      error the outdated view happens to trip.
    * The caller named none: the handler compare-and-sets against the etag
      it has JUST read. Its guards and its payload were computed from that
      read — the append-only party arrays, the invoiced wall, the phase
      already carried — so a write landing between it and the commit must
      be refused, never silently overwritten.

    ``''`` is a real value: the etag of a legacy record that never had one.
    """
    current = concurrency.etag_of(existing)
    if "expected_etag" in args:
        wanted = str(args.get("expected_etag") or "")
        if wanted != current:
            raise _stale_refusal(tool, subject, existing)
        return wanted
    return current


def _raise_if_outcome_uncertain(errors: list[str], *, reread: str) -> None:
    """Raise the model's uncertain-create answer (finitions, robustness-1)
    as the connector's « outcome uncertain » refusal, KEEPING the
    idempotency claim.

    The creators that mint a fresh uuid4 read the id back when their write
    raises (``concurrency.settle_failed_create``); only when that read-back
    fails too do they answer ``WRITE_OUTCOME_UNCERTAIN_ERROR`` — the record
    MAY exist. Raised as a plain refusal, ``run_write`` would RELEASE the
    claim, even under the ``required`` policy, and the same-key retry the
    protocol prescribes would write a second record under a new uuid4 — up
    to 60 occurrences for a series, a billable row the next invoice sweeps.
    With ``keep_claim`` the same-key retry is refused « en cours » /
    « interrompu » instead. *reread* names the read that tells.
    """
    if concurrency.is_outcome_uncertain(errors):
        raise _outcome_uncertain_refusal(reread=reread)


def _outcome_uncertain_refusal(*, reread: str) -> ToolArgumentError:
    """The refusal :func:`_raise_if_outcome_uncertain` raises — built here so
    a handler that learns of the uncertainty from a SERVICE refusal (a
    generation's ``save_uncertain``, the « incertain » lot) raises the very
    same one, ``keep_claim`` included."""
    return ToolArgumentError(
        "Issue INCERTAINE : " + concurrency.WRITE_OUTCOME_UNCERTAIN_ERROR
        + f" Relisez {reread} AVANT toute nouvelle tentative : si "
        "l'enregistrement y figure, il est fait — ne le recréez pas. "
        "Sinon, réessayez avec la MÊME idempotency_key, jamais une "
        "nouvelle : elle reste réservée à cet appel.",
        reason="write_outcome_uncertain", keep_claim=True,
    )


def _raise_if_stale(
    errors: list[str], *, tool: str, subject: str,
    reread: Callable[[], Optional[dict]],
    readers: Optional[tuple[str, ...]] = None,
) -> None:
    """Turn the model's concurrency refusal into the named French refusal.

    The model refuses when a write landed between the handler's read and
    the commit; *reread* fetches the record again, best-effort, only to name
    the time of that write.

    It also names the model's FAILED-READ refusal (finitions, sync-3):
    ``update_hearing`` / ``update_task`` / ``update_note`` /
    ``update_partie`` re-read strictly and answer
    ``concurrency.READ_UNAVAILABLE_ERROR`` when that read fails — raised here
    under reason ``read_unavailable`` (the stop-the-batch signal of
    OBSERVABILITY.md), never the « … introuvable » their fail-open getters
    used to report about a record that exists.
    """
    if concurrency.is_read_unavailable(errors):
        raise ToolArgumentError(concurrency.READ_UNAVAILABLE_ERROR,
                                reason="read_unavailable")
    if not concurrency.is_stale(errors):
        return
    try:
        current = reread()
    except Exception:
        current = None
    raise _stale_refusal(tool, subject, current, readers)


def _refuse_if_invoiced(row: dict, kind: str) -> None:
    """Refuse an edit on an invoiced row, before the model is reached.

    The model refuses too; this pre-read exists so the refusal NAMES the
    invoice and the way out instead of surfacing a bare model error. (It
    was written for the `dry_run` contract, removed 2026-08-27, and is
    kept for the message.) The remedy named is real — voiding the invoice
    releases every source still attached to it (``void_invoice_report``
    sets invoiced back to False), and since lot 3b the connector can void
    it too (``update_invoice``, status annulée) — REFUSED while a payment
    stands on the invoice (reverse it first, in the application). The
    number is never given back.
    """
    if not row.get("invoiced"):
        return
    raise ToolArgumentError(
        f"{kind} est déjà porté(e) à la facture "
        f"{row.get('invoice_id') or '(inconnue)'}. Une entrée facturée ne "
        "se corrige plus — seule sa phase du litige reste reclassable "
        "(set_time_entry_phase_bulk, set_expense_phase_bulk). Pour la libérer : "
        "annulez la facture (update_invoice avec status « annulée », ou "
        "dans l'application), possible tant qu'aucun paiement n'y est "
        "inscrit — sinon, contre-passez d'abord son écriture au registre "
        "(dans l'application, ou par les outils comptables : "
        "reverse_register_entry) ; ses "
        "entrées et déboursés redeviennent alors modifiables, et son "
        "numéro, lui, reste attaché à la facture annulée."
    )


def _apply_legacy_ref(args: dict, data: dict, collection: str) -> None:
    """Carry the import anchor onto a create, refusing a collision.

    One keyed query per create — the point of the anchor is that a resumed
    import finds what it already wrote instead of writing it twice, and
    detection without refusal would only report the damage after the fact.
    """
    ref = _legacy_ref_of(args)
    if not ref:
        return
    _refuse_legacy_ref_collision(collection, ref)
    data["legacy_ref"] = ref


def _legacy_ref_of(args: dict) -> str:
    """The cleaned ``legacy_ref`` a create names, or "" when it names none.

    One reading for :func:`_apply_legacy_ref` and the bulk creators' in-batch
    duplicate check, so the two can never disagree on what « the same
    reference » is. Raises the field's refusal (too long, chevrons)."""
    if "legacy_ref" not in args:
        return ""
    return _clean_entity_text(str(args["legacy_ref"] or ""), "legacy_ref")


# The refusal of a collision check whose query FAILED. Every caller runs the
# check before its first write, so « rien n'a été enregistré » is true of
# each of them.
_LEGACY_REF_UNREADABLE = (
    "La vérification de la référence d'origine n'a pas pu être lue — "
    "réessayez ; rien n'a été enregistré."
)


def _refuse_legacy_ref_collision(collection: str, legacy_ref: str) -> None:
    """Un legacy_ref déjà pris est un doublon en préparation.

    Requête à clé, donc bon marché — contrairement à un rapprochement de noms
    qui balaierait toute la collection à CHAQUE création, soit O(N²) sur
    l'opération même qui crée N contacts. C'est aussi la seule identité
    EXACTE dont dispose une reprise ; ``utils/rapprochement`` propose et ne
    tranche jamais, par doctrine.

    Une requête qui ÉCHOUE refuse sous ``read_unavailable`` (2026-09-30),
    jamais une exception brute. ``find_by_legacy_ref`` lève à dessein — une
    erreur avalée se lirait « absent » et frapperait un doublon —, mais levée
    telle quelle elle sortait du gestionnaire comme une erreur interne, et
    ``run_write`` GARDE la réservation d'un outil à clé REQUISE pour toute
    autre exception qu'un refus : la même clé était ensuite refusée « encore
    en cours » puis « interrompu », pour un appel qui n'avait rien écrit
    (la vérification précède toute écriture chez chacun des appelants). Le
    refus libère la réservation, dit « réessayez », et arrête un lot sous
    son propre motif — un créateur en lot fait jusqu'à 50 de ces requêtes.
    """
    if not legacy_ref:
        return
    from models import find_by_legacy_ref

    try:
        existing = find_by_legacy_ref(collection, legacy_ref, limit=1)
    except Exception:
        log_unexpected("mcp write: legacy_ref check unreadable")
        raise ToolArgumentError(
            _LEGACY_REF_UNREADABLE, reason="read_unavailable")
    if existing:
        raise ToolArgumentError(
            f"La référence d'origine « {legacy_ref} » est déjà portée par "
            f"l'enregistrement {existing[0].get('id', '?')}. Utilisez "
            "find_imported pour le retrouver, ou corrigez-le plutôt que d'en "
            "créer un second — rien ici ne peut supprimer un doublon."
        )


# ── 36. get_import_audit (read) ─────────────────────────────────────────

_AUDIT_INVOICE_CAP = 50


def _audit_dossier(args: dict) -> Optional[dict]:
    dossier_id = args.get("dossier_id")
    file_number = args.get("file_number")
    if bool(dossier_id) == bool(file_number):
        raise ToolArgumentError(
            "Provide exactly one of `dossier_id` or `file_number`"
        )
    if file_number:
        return dossier_model.get_dossier_by_file_number(file_number)
    return dossier_model.get_dossier(dossier_id)


def _audit_totals(rows: list[dict]) -> dict:
    invoiced = [r for r in rows if r.get("invoiced")]
    unbilled = [r for r in rows if not r.get("invoiced")]
    block = {
        "count": len(rows),
        "invoiced_count": len(invoiced),
        "uninvoiced_count": len(unbilled),
        "created_via_mcp_count": sum(
            1 for r in rows if r.get("created_via") == "mcp"
        ),
        "unphased_count": sum(1 for r in rows if not r.get("phase")),
    }
    _money(block, "amount", sum(int(r.get("amount") or 0) for r in rows))
    _money(
        block, "uninvoiced_amount",
        sum(int(r.get("amount") or 0) for r in unbilled),
    )
    return block


def get_import_audit(args: dict) -> dict:
    d = _audit_dossier(args)
    if d is None:
        return {
            "found": False,
            "dossier_id": args.get("dossier_id"),
            "file_number": args.get("file_number"),
        }

    did = d.get("id", "")
    entries, entries_cursor = time_entry_model.list_time_entries_page(
        dossier_id=did, limit=_FETCH_CAP
    )
    expenses, expenses_cursor = expense_model.list_expenses_page(
        dossier_id=did, limit=_FETCH_CAP
    )
    invoices = invoice_model.list_invoices(dossier_id=did)
    invoices_truncated = len(invoices) > _AUDIT_INVOICE_CAP
    invoices = invoices[:_AUDIT_INVOICE_CAP]

    invoice_blocks = []
    for inv in invoices:
        items = invoice_model.list_line_items(inv.get("id", ""))
        invoice_blocks.append({"invoice": inv, "line_items": items})

    # A truncated source window would make an invoice's own line items look
    # orphaned. Suppress the two checks that compare against it rather than
    # manufacture a « source introuvable » out of a paging boundary — the
    # coverage report's rule: a shortened report must never pass for a clean
    # one, and it must never accuse an import that is actually fine.
    # Two ways the source population can be untrustworthy, and BOTH must
    # suppress the checks that compare an invoice's line items against it.
    # A truncated page is the obvious one. The second is a swallowed read:
    # list_*_page fails OPEN to ([], None), so a Firestore blip is
    # indistinguishable from « this dossier has no work » — and then every
    # line item on every invoice looks orphaned, producing IMP-03/IMP-06
    # manquements against an import that is perfectly fine. When the
    # invoices themselves cite sources and the source population came back
    # empty, the state is ambiguous, so we suppress and SAY SO rather than
    # accuse.
    cites_sources = any(
        (item.get("source_id") or "")
        for block in invoice_blocks
        for item in block["line_items"]
    )
    sources_empty_but_cited = cites_sources and not entries and not expenses
    sources_complete = (
        entries_cursor is None
        and expenses_cursor is None
        and not sources_empty_but_cited
    )
    skip = frozenset() if sources_complete else frozenset(
        import_audit.NEEDS_COMPLETE_SOURCES
    )

    ctx = {
        "dossier": d,
        "time_entries": entries,
        "expenses": expenses,
        "invoices": invoice_blocks,
    }
    findings = import_audit.run_checks(ctx, skip=skip)

    rows_invoices = []
    for block in invoice_blocks:
        inv = block["invoice"]
        items = block["line_items"]
        row = {
            "id": inv.get("id", ""),
            "invoice_number": inv.get("invoice_number", ""),
            "date": date_str(_as_utc(inv.get("date"))),
            "status": inv.get("status", ""),
            "legacy_ref": inv.get("legacy_ref", ""),
            "line_count": len(items),
        }
        _money(row, "total", inv.get("total", 0))
        _money(
            row, "line_items_total",
            sum(int(i.get("amount") or 0) for i in items),
        )
        row["subtotal_matches_line_items"] = (
            None if not items
            else row["line_items_total_cents"] == int(inv.get("subtotal") or 0)
        )
        rows_invoices.append(row)

    return {
        "found": True,
        "dossier": _dossier_row(d),
        "completeness": {
            "has_client": bool(d.get("client_ids")),
            "closed_without_closed_date": bool(
                d.get("status") in import_audit.CLOSED_STATUSES
                and not d.get("closed_date")
            ),
            "hourly_rate_is_default": (
                int(d.get("hourly_rate") or 0)
                == int(dossier_model.field_defaults().get("hourly_rate") or 0)
            ),
            "legacy_ref": d.get("legacy_ref", ""),
        },
        "time": _audit_totals(entries),
        "expenses": _audit_totals(expenses),
        "invoices": rows_invoices,
        "findings": findings,
        "checks_skipped": sorted(skip),
        "truncated": bool(not sources_complete or invoices_truncated),
    }


# ── 37. create_partie (WRITE) ───────────────────────────────────────────

# Les champs d'identité que les deux outils de contact adressent. NI la
# conformité (identity_verified*, conflict_check*, kyc_document_ids), NI les
# mandataires, NI birth_date : une machine n'atteste pas qu'une identité a
# été vérifiée, et un `mandataires: []` partiel effacerait la liste.
_PARTIE_TEXT_FIELDS = (
    "prefix", "first_name", "middle_name", "last_name", "suffix",
    "organization_name", "trade_name", "governing_law", "language", "gender",
    "pronouns", "occupation", "job_title", "organization", "email",
    "email_work", "phone_home", "phone_cell", "phone_work", "fax",
    "bar_number", "company_neq", "notes", "legacy_ref",
    "numero_tps", "numero_tvq", "categorie_depense_defaut",
    "numero_compte_fournisseur",
)


def _partie_payload(args: dict) -> dict:
    """Liste blanche PAR PRÉSENCE des champs de contact fournis."""
    data = {
        key: _clean_partie_text(value, key)
        for key, value in _supplied(args, _PARTIE_TEXT_FIELDS).items()
    }
    if "contact_role" in args:
        data["contact_role"] = args["contact_role"]
    data.update(_require_address_bloc(args, "address"))
    data.update(_require_address_bloc(args, "work_address"))
    return data


def _partie_entity(doc: dict) -> dict:
    return {
        "id": doc.get("id", ""),
        "dossier_id": "",
        "label": partie_model.display_name(doc),
        "type": doc.get("type", ""),
        "contact_role": doc.get("contact_role", ""),
        "legacy_ref": doc.get("legacy_ref", ""),
        # The etag the model just WROTE: the next update_partie presents it.
        "etag": concurrency.etag_of(doc),
    }


def _partie_write_result(doc: dict, *, verb: str, wrote: bool = True) -> dict:
    """Success payload of a contact write — and its CardDAV bump.

    ``wrote=False`` is a NO-OP (lot 4b: a representation or a compliance
    status already so): nothing was stored, so nothing is bumped — a bump
    would tell DavX5 to re-fetch an addressbook that did not change — and
    both sync keys read ``false`` with no warning, the
    ``_entity_write_result(wrote=)`` rule. The keys are still EMITTED: the
    declared outputSchema requires them.
    """
    payload: dict[str, Any] = {
        verb: True,
        "entity_type": "partie",
        "entity": _partie_entity(doc),
        "warnings": [],
    }
    if not wrote:
        payload["ctag_bumped"] = False
        payload["dav_synced"] = False
        return payload
    bumped = _bump_parties_ctag(doc)
    payload["ctag_bumped"] = bumped
    # Visibility, never the bump alone (the closed-dossier rule of
    # _entity_write_result): a « fournisseur » is never in DavX5's address
    # book (services/carnet.py), so the phone never sees it.
    payload["dav_synced"] = bumped and contact_roles.in_address_book(doc)
    if not bumped:
        payload["warnings"].append(
            "Le contact est enregistré, mais la synchronisation CardDAV n'a "
            "pas pu être déclenchée : le téléphone peut ne pas le refléter "
            "avant la prochaine modification de ce contact. Ne pas réessayer."
        )
    return payload


def create_partie(args: dict) -> dict:
    return run_write(
        "create_partie", args, lambda: _create_partie_impl(args)
    )


def _create_partie_impl(args: dict) -> dict:
    partie_type = args.get("type") or ""
    data = _partie_payload(args)
    data["type"] = partie_type

    # XOR miroir : le validateur du connecteur ne connaît pas oneOf, donc le
    # contrôle vit ici. Il refuse en français, en nommant le champ, avant
    # que le modèle ne soit atteint.
    if partie_type == "individual" and not data.get("last_name", "").strip():
        raise ToolArgumentError(
            "Un contact « individual » exige `last_name`."
        )
    if partie_type == "organization" and not data.get(
        "organization_name", ""
    ).strip():
        raise ToolArgumentError(
            "Un contact « organization » exige `organization_name`."
        )
    if partie_type == "individual" and data.get("organization_name", "").strip():
        raise ToolArgumentError(
            "Les champs de personne physique et de personne morale ne se "
            "mélangent pas : choisissez le `type` qui correspond."
        )
    if partie_type == "organization" and (
        data.get("first_name", "").strip() or data.get("last_name", "").strip()
    ):
        raise ToolArgumentError(
            "Les champs de personne physique et de personne morale ne se "
            "mélangent pas : choisissez le `type` qui correspond."
        )

    _refuse_legacy_ref_collision("parties", data.get("legacy_ref", ""))

    partie, errors = partie_model.create_partie(data)
    _raise_if_outcome_uncertain(errors, reread="list_parties")
    if errors:
        raise ToolArgumentError("; ".join(errors))
    return _partie_write_result(partie, verb="created")


# ── 38. update_partie (WRITE — remplace la valeur nommée) ───────────────


def update_partie(args: dict) -> dict:
    return run_write(
        "update_partie", args, lambda: _update_partie_impl(args)
    )


def _update_partie_impl(args: dict) -> dict:
    partie_id = (args.get("partie_id") or "").strip()
    if not partie_id:
        raise ToolArgumentError("`partie_id` est requis.")
    # STRICT (finitions, sync-6): an outage is never « Contact introuvable ».
    existing = _read_for_write(partie_model.get_partie_strict, partie_id,
                               unreadable=_PARTIE_UNREADABLE)
    if existing is None:
        raise ToolArgumentError(
            f"Contact introuvable : {partie_id}. Utilisez list_parties ou "
            "find_imported pour obtenir un partie_id valide."
        )
    expected = _expected_etag(
        args, existing, tool="update_partie",
        subject="Ce contact a été modifié",
    )

    data = _partie_payload(args)
    # `id` n'est PAS adressable au schéma, et ne doit jamais l'être : le
    # modèle fusionne sans le re-fixer, donc un id fourni corromprait le CHAMP
    # id sans changer le chemin du document — ce qui casse en silence la
    # pagination par curseur et les scans de mandataires.
    data.pop("id", None)
    if not data:
        raise ToolArgumentError(
            "Aucun champ à corriger : fournissez au moins un champ."
        )

    if "legacy_ref" in data and data["legacy_ref"] != existing.get("legacy_ref", ""):
        _refuse_legacy_ref_collision("parties", data["legacy_ref"])

    partie, errors = partie_model.update_partie(
        partie_id, data, expected_etag=expected
    )
    _raise_if_stale(
        errors, tool="update_partie", subject="Ce contact a été modifié",
        reread=lambda: partie_model.get_partie(partie_id),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))
    return _partie_write_result(partie, verb="updated")


# ══════════════════════════════════════════════════════════════════════
# Lot 4b — CONTACTS: a contact's representations, and the PRESUMED
# compliance inscription (D7)
# ══════════════════════════════════════════════════════════════════════
#
# Both write a contact through models/partie — the one-representation
# helpers of lot 4a, and update_kyc_status with source « mcp » — whose
# rules every path meets (the forward and reverse mandataire rules, the
# « never over the lawyer's attestation » rule). Contacts ARE DAV-exposed
# (CardDAV): every write bumps « parties » through _partie_write_result,
# even though vCard carries neither mandataires nor compliance — the etag
# moves, and without the bump DavX5's next If-Match PUT answers 412.

_PARTIE_SUBJECT = "Ce contact a été modifié"
_PARTIE_NOT_FOUND = (
    "Contact introuvable : {id}. Utilisez list_parties pour obtenir un "
    "partie_id valide."
)
_NOTE_UNREADABLE = (
    "La note n'a pas pu être lue — réessayez. Rien n'a été écrit."
)
_TASK_UNREADABLE = (
    "La tâche n'a pas pu être lue — réessayez. Aucune tâche n'a été modifiée."
)
_PARTIE_UNREADABLE = (
    "Le contact n'a pas pu être lu : rien n'a été modifié. Réessayez dans un "
    "instant."
)


def _read_partie_for_write(partie_id: str) -> dict:
    """The contact, read STRICTLY — an outage is never « introuvable » (the
    fail-open get_partie would send the caller hunting for, or re-creating,
    a contact that exists; review of lot 4b step 3). An id that cannot name
    one record is « introuvable », never read (see :func:`_read_for_write`)."""
    if not document_model.is_addressable_id(partie_id):
        existing = None
    else:
        try:
            existing = partie_model.get_partie_strict(partie_id)
        except Exception:
            log_unexpected("mcp contact write: contact unreadable")
            raise ToolArgumentError(_PARTIE_UNREADABLE,
                                    reason="read_unavailable")
    if existing is None:
        raise ToolArgumentError(_PARTIE_NOT_FOUND.format(id=partie_id))
    return existing


def _other_partie_exists(partie_id: str) -> bool:
    """Whether the contact a link NAMES (a mandataire, a party's lawyer)
    exists — read strictly, so an outage refuses as unreadable instead of
    « introuvable ». An id that cannot name one record exists nowhere
    (see :func:`_read_for_write`)."""
    if not document_model.is_addressable_id(partie_id):
        return False
    try:
        return partie_model.get_partie_strict(partie_id) is not None
    except Exception:
        log_unexpected("mcp link write: named contact unreadable")
        raise ToolArgumentError(_PARTIE_UNREADABLE, reason="read_unavailable")


# ── update_partie_mandataire (WRITE — LINKS) ─────────────────────────────

_MANDATAIRE_ACTIONS = ("add", "update", "remove")
# What each action accepts beside the two ids — anything else is refused by
# name (a `kind` on a remove would otherwise be silently ignored).
_MANDATAIRE_ACTION_ARGS = {
    "add": ("kind", "notes", "expected_etag"),
    "update": ("kind", "notes", "expected_etag"),
    "remove": ("expected_etag",),
}
_MANDATAIRE_ARGS = ("kind", "notes", "expected_etag")


def update_partie_mandataire(args: dict) -> dict:
    return run_write(
        "update_partie_mandataire", args,
        lambda: _update_partie_mandataire_impl(args),
    )


def _update_partie_mandataire_impl(args: dict) -> dict:
    action = args.get("action")
    if action not in _MANDATAIRE_ACTIONS:
        raise ToolArgumentError("`action` : add, update ou remove.")
    stray = [k for k in _MANDATAIRE_ARGS
             if k in args and k not in _MANDATAIRE_ACTION_ARGS[action]]
    if stray:
        raise ToolArgumentError(
            f"`action` « {action} » n'accepte pas "
            + ", ".join(f"`{k}`" for k in stray) + "."
        )
    partie_id = str(args.get("partie_id") or "").strip()
    mandataire_id = str(args.get("mandataire_partie_id") or "").strip()
    if not partie_id or not mandataire_id:
        raise ToolArgumentError(
            "`partie_id` (le contact représenté) et `mandataire_partie_id` "
            "sont requis."
        )
    if action == "add" and "kind" not in args:
        raise ToolArgumentError(
            "`kind` est requis pour ajouter une représentation."
        )
    if action == "update" and "kind" not in args and "notes" not in args:
        raise ToolArgumentError(
            "Rien à modifier : donnez `kind` et/ou `notes`."
        )
    existing = _read_partie_for_write(partie_id)
    expected = _expected_etag(
        args, existing, tool="update_partie_mandataire",
        subject=_PARTIE_SUBJECT,
    )
    stored_entry = next(
        (e for e in (existing.get("mandataires") or [])
         if isinstance(e, dict)
         and str(e.get("id") or "").strip() == mandataire_id), None)

    if action == "add":
        # Named here, where the model would say only « Mandataire
        # introuvable » without the way to find a valid id.
        if not _other_partie_exists(mandataire_id):
            raise ToolArgumentError(
                f"Mandataire introuvable : {mandataire_id}. Utilisez "
                "list_parties pour obtenir l'id d'un contact existant."
            )
        doc, errors, report = partie_model.add_partie_mandataire(
            partie_id, mandataire_id, kind=args.get("kind"),
            notes=args.get("notes", ""), expected_etag=expected,
        )
    elif action == "update":
        doc, errors, report = partie_model.update_partie_mandataire(
            partie_id, mandataire_id, kind=args.get("kind"),
            notes=args.get("notes"), expected_etag=expected,
        )
    else:
        doc, errors, report = partie_model.remove_partie_mandataire(
            partie_id, mandataire_id, expected_etag=expected,
        )
    _raise_if_stale(
        errors, tool="update_partie_mandataire", subject=_PARTIE_SUBJECT,
        reread=lambda: partie_model.get_partie(partie_id),
    )
    if errors:
        message = "; ".join(errors)
        if errors == [partie_model.MANDATAIRE_NOT_LISTED]:
            message += " get_partie liste ses mandataires."
        elif errors == [partie_model.MANDATAIRE_ALREADY_LISTED]:
            message += " (action update)"
        raise ToolArgumentError(message)

    # ── Committed (or nothing to write): nothing below may refuse. ─────
    changed = bool(report.get("changed"))
    payload = _partie_write_result(doc, verb="updated", wrote=changed)
    if action == "remove":
        notes_after = str((stored_entry or {}).get("notes") or "")
    else:
        notes_after = str(report.get("notes") or "")
    payload.update({
        "action": action,
        "outcome": "applied" if changed else "unchanged",
        "mandataire": {
            "partie_id": mandataire_id,
            "kind": str(report.get("kind") or ""),
            "has_notes": bool(notes_after.strip()),
        },
        "mandataires_count": int(report.get("mandataires_count") or 0),
        "journaled": bool(report.get("journaled")),
    })
    if not changed:
        payload["warnings"].append(
            "Cette représentation est déjà ainsi : rien n'a été écrit."
        )
    elif action == "remove":
        payload["warnings"].append(
            "Le LIEN est retiré ; le contact mandataire lui-même reste, "
            "inchangé. "
            + ("Le retrait est inscrit au journal des suppressions "
               "(list_deletions, mandataire)." if report.get("journaled") else
               "Le retrait n'a pas pu être inscrit au journal des "
               "suppressions.")
        )
    return payload


# ── record_kyc_status (WRITE — ATTEST, PRESUMED) ─────────────────────────

# The tool's check names → fields: the one mapping of utils/kyc, which the
# registry's enum derives from too.
_KYC_CHECK_FIELDS = kyc.CHECK_FIELDS
# models/partie sanitizes every string at 2000: a combined text past it
# would be TRUNCATED in silence — refused instead, before the model.
_KYC_NOTES_CEILING = 2000
_KYC_NOTE_MAX = 1000
_KYC_NOT_A_CLIENT = (
    "Une vérification d'identité ou de conflits ne s'inscrit que pour un "
    "client — un contact de rôle « client », ou client d'un dossier : la "
    "fiche de tout autre contact ne la montre pas, le juriste ne pourrait "
    "ni la voir ni la confirmer."
)
_KYC_CLIENTS_UNREADABLE = (
    "Les dossiers de ce contact n'ont pas pu être lus pour vérifier qu'il en "
    "est client : rien n'a été écrit. Réessayez dans un instant."
)
_KYC_LAWYERS = (
    "Seul le juriste peut modifier une vérification qu'il a consignée ou "
    "confirmée : rien n'a été écrit. Si elle doit changer, dites-le-lui "
    "(get_partie : {field}_source « juriste », ou {field}_presumed false)."
)


def _require_kyc_client(existing: dict, partie_id: str) -> None:
    """The fiche shows its Conformité section to a « client » contact and
    to any client of a dossier (routes/parties) — the connector inscribes
    nowhere the lawyer could not see it, and so never confirm it."""
    if existing.get("contact_role") == "client":
        return
    try:
        dossiers = dossier_model.list_dossiers_for_partie_strict(partie_id)
    except Exception:
        log_unexpected("mcp record_kyc_status: dossiers unreadable")
        raise ToolArgumentError(_KYC_CLIENTS_UNREADABLE)
    if not any(partie_id in (d.get("client_ids") or []) for d in dossiers):
        raise ToolArgumentError(_KYC_NOT_A_CLIENT)


def _kyc_notes_with(existing: dict, field: str, raw: str) -> str:
    """The check's notes with *raw* APPENDED under a dated line — the
    STORED string, checked whole (the append_to_note lesson: TAG_RE spans
    lines, so an unpaired « < » already stored plus a « > » in the addition
    would delete ACROSS the join — each half survives alone)."""
    note = raw.strip()
    if len(note) > _KYC_NOTE_MAX:
        raise ToolArgumentError(
            f"`notes` dépasse {_KYC_NOTE_MAX} caractères : rien n'a été "
            "écrit."
        )
    if not _survives_storage(note, _KYC_NOTES_CEILING):
        raise ToolArgumentError(
            "`notes` contient du texte entre chevrons qui serait supprimé à "
            f"l'enregistrement. {_CHEVRON_ADVICE}"
        )
    line = (f"[{deadlines.today_mtl().isoformat()} — inscrit par Claude] "
            f"{note}")
    stored = str(existing.get(kyc.notes_key(field)) or "")
    combined = f"{stored}\n\n{line}" if stored.strip() else line
    if len(combined) > _KYC_NOTES_CEILING:
        raise ToolArgumentError(
            "Les notes de cette vérification dépasseraient "
            f"{_KYC_NOTES_CEILING} caractères avec cet ajout : rien n'a été "
            "écrit. Abrégez-le."
        )
    if not _survives_storage(combined, _KYC_NOTES_CEILING):
        raise ToolArgumentError(
            "Les notes déjà enregistrées de cette vérification contiennent "
            "des chevrons (< >) : les réenregistrer avec l'ajout en "
            "supprimerait une partie. Rien n'a été écrit — elles se "
            "corrigent dans l'application."
        )
    return combined


def record_kyc_status(args: dict) -> dict:
    return run_write(
        "record_kyc_status", args, lambda: _record_kyc_status_impl(args)
    )


def _record_kyc_status_impl(args: dict) -> dict:
    partie_id = str(args.get("partie_id") or "").strip()
    if not partie_id:
        raise ToolArgumentError("`partie_id` est requis.")
    field = _KYC_CHECK_FIELDS.get(args.get("check"))
    if field is None:
        raise ToolArgumentError(
            "`check` : " + " ou ".join(_KYC_CHECK_FIELDS) + ".")
    status = str(args.get("status") or "")
    if status not in kyc.STATUSES[field]:
        raise ToolArgumentError(
            f"`status` : pour la vérification « {args.get('check')} », "
            + ", ".join(kyc.STATUSES[field]) + "."
        )
    existing = _read_partie_for_write(partie_id)
    _require_kyc_client(existing, partie_id)
    expected = _expected_etag(
        args, existing, tool="record_kyc_status", subject=_PARTIE_SUBJECT,
    )
    if kyc.is_decided(existing, field):
        # The model refuses it too; said here with the field to read.
        raise ToolArgumentError(
            _KYC_LAWYERS.format(field=field), reason="kyc_lawyer_attestation",
        )
    status_before = kyc.stored_status(existing, field)
    raw = args.get("notes")
    combined = (_kyc_notes_with(existing, field, str(raw))
                if raw is not None and str(raw).strip() else None)

    wrote = status != status_before or combined is not None
    doc = existing
    if wrote:
        doc, errors = partie_model.update_kyc_status(
            partie_id, field, status, combined,
            source=kyc.SOURCE_MCP, expected_etag=expected,
        )
        _raise_if_stale(
            errors, tool="record_kyc_status", subject=_PARTIE_SUBJECT,
            reread=lambda: partie_model.get_partie(partie_id),
        )
        if errors == [kyc.LAWYER_ATTESTATION]:
            raise ToolArgumentError(
                _KYC_LAWYERS.format(field=field),
                reason="kyc_lawyer_attestation",
            )
        if errors:
            raise ToolArgumentError("; ".join(errors))

    # ── Committed (or nothing to write): nothing below may refuse. ─────
    presumed = kyc.is_presumed(doc, field)
    payload = _partie_write_result(doc, verb="recorded", wrote=wrote)
    payload.update({
        "outcome": "applied" if wrote else "unchanged",
        "kyc": {
            "check": args.get("check"),
            "field": field,
            "status_before": status_before,
            "status_after": kyc.stored_status(doc, field),
            "source": kyc.SOURCE_MCP,
            "presumed": presumed,
            "confirmation_required": presumed,
            "recorded_at": iso_mtl(_as_utc(doc.get(kyc.date_key(field)))),
            "notes_appended": combined is not None,
        },
    })
    warnings = payload["warnings"]
    if not wrote:
        warnings.append(
            "La vérification est déjà dans cet état : rien n'a été écrit."
        )
    if presumed:
        # Quoted as the fiche composes it (routes/parties._kyc_view): the
        # badge « <statut> (présumé) », then « inscrit par Claude le <jour>
        # — à confirmer » — never a wording the lawyer will not find there.
        stored = kyc.stored_status(doc, field)
        inscribed = _as_utc(doc.get(kyc.date_key(field)))
        day = (format_date_fr(inscribed.astimezone(MTL).date())
               if isinstance(inscribed, datetime) else "")
        attribution = (f"inscrit par Claude le {day} — à confirmer" if day
                       else "inscrit par Claude — à confirmer")
        warnings.append(
            "Inscrite comme PRÉSUMÉE : la fiche l'affiche « "
            f"{kyc.STATUS_LABELS.get(stored, stored)} (présumé) », « "
            f"{attribution} », jusqu'au « Confirmer » du juriste, et le "
            "rapport de couverture la garde OUVERTE d'ici là. Ce connecteur "
            "ne la confirme jamais."
        )
    if wrote and status == "conflit_détecté":
        warnings.append(
            "Un CONFLIT D'INTÉRÊTS présumé est inscrit : signalez-le au "
            "juriste sans délai — la fiche le montre en rouge."
        )
    if (wrote and status_before == "conflit_détecté"
            and kyc.stored_status(doc, field) != "conflit_détecté"):
        # A presumed conflict is an ALARM the lawyer may not have seen yet;
        # replacing it (with « vérifié » or a withdrawal) must never pass
        # in silence — under-warning is the side that costs.
        warnings.append(
            "Vous remplacez un CONFLIT D'INTÉRÊTS présumé que ce connecteur "
            "avait inscrit : dites-le au juriste — la fiche ne le montre plus "
            "en rouge."
        )
    if (wrote and status == kyc.NON_VERIFIE
            and status_before in kyc.DECIDED[field]):
        warnings.append(
            "Votre inscription présumée est retirée : la vérification "
            f"redevient « {kyc.STATUS_LABELS[kyc.NON_VERIFIE]} »."
        )
    if wrote:
        try:
            log_partie_event(
                "kyc_recorded", partie_id, field=field, via="mcp",
                status_changed=status != status_before, presumed=presumed,
                notes_appended=combined is not None,
            )
        except Exception:
            log_unexpected("mcp record_kyc_status logging failed")
    return payload


# ── 41-42. update_time_entry / update_expense (WRITE — remplacent) ──────


def _billing_edit(
    args: dict,
    *,
    id_key: str,
    kind: str,
    entity_type: str,
    getter,
    updater,
    mover,
    text_fields: tuple,
    legacy_collection: str,
    entity_builder,
    tool: str,
    stale_subject: str,
) -> dict:
    """Shared body of the two billing editors.

    Presence-only whitelist throughout — the most dangerous line of the
    family would be ``args.get("billable", True)``: it would silently re-bill
    an entry deliberately marked non-billable AND rematerialise its amount,
    the model recomputing on every save. Same for a defaulted ``taxable``,
    which would add QST to a non-taxable disbursement.

    ``dossier_id`` (lot 3b) MOVES the row, by the ONE rule of
    ``models/billing_move`` — through *mover* (``move_time_entry`` /
    ``move_expense``: a partial write of the dossier link and its two
    labels, nothing else) when it is the only change, through *updater*
    (which applies the same rule inside its own transaction) when fields
    change with it. The « from » confirmation the move demands is the
    dossier this handler READ; the etag it compares against is that read's,
    so a row moved or edited since is refused, never re-filed on a stale
    view. The target is resolved first, like every write's dossier.
    """
    row_id = (args.get(id_key) or "").strip()
    if not row_id:
        raise ToolArgumentError(f"`{id_key}` est requis.")
    existing = _read_for_write(
        getter, row_id,
        unreadable=(f"{kind} n'a pas pu être "
                    f"{'lue' if kind.startswith('Cette') else 'lu'} — "
                    "réessayez. Rien n'a été écrit."))
    if existing is None:
        raise ToolArgumentError(f"{kind} introuvable : {row_id}.")
    stored_dossier = str(existing.get("dossier_id") or "")
    # A call naming ONLY the dossier the row is already in is the replay of
    # a move that succeeded — answered BEFORE the etag, like the model's own
    # move (review of lot 3b): the move regenerated the etag, so the
    # caller's pre-move expected_etag would otherwise read as a false
    # conflict. Nothing is written either way.
    if ("dossier_id" in args
            and str(args.get("dossier_id") or "").strip() == stored_dossier
            and stored_dossier
            and not set(args) - {id_key, "dossier_id", "expected_etag",
                                 "idempotency_key"}):
        return _entry_unmoved(existing, kind, entity_type, entity_builder)
    expected = _expected_etag(args, existing, tool=tool, subject=stale_subject)
    _refuse_if_invoiced(existing, kind)

    target: Optional[dict] = None
    if "dossier_id" in args:
        wanted = str(args.get("dossier_id") or "").strip()
        if not wanted:
            raise ToolArgumentError(
                "`dossier_id` ne peut pas être vide : une entrée de temps ou "
                "un déboursé appartient toujours à un dossier."
            )
        if wanted != stored_dossier:
            _wanted, target = _resolve_write_dossier(
                {"dossier_id": wanted}, required=True)
            # The id the caller named and the resolver found — never the
            # record's own copy of it.
            target = {**target, "id": wanted}

    data: dict[str, Any] = {}
    for field in text_fields:
        if field in args:
            data[field] = _clean_entity_text(str(args[field] or ""), field)
    if "date" in args:
        when = _write_date(args, "date", required=True)
        if when is not None:
            data["date"] = when
    if "hours" in args:
        data["hours"] = _clean_hours(args["hours"])
    if "rate_cents" in args:
        rate = int(args["rate_cents"])
        if rate < 0:
            raise ToolArgumentError("`rate_cents` ne peut pas être négatif.")
        data["rate"] = rate
    if "amount_cents" in args:
        amount = int(args["amount_cents"])
        if amount <= 0:
            raise ToolArgumentError(
                "`amount_cents` doit être un montant positif en cents."
            )
        data["amount"] = amount
    for flag in ("billable", "taxable"):
        if flag in args:
            data[flag] = bool(args[flag])
    if "category" in args:
        data["category"] = args["category"]

    pair = _optional_phase_pair(args)
    if pair is not None:
        data["phase"], data["sous_phase"] = pair

    if "legacy_ref" in data and data["legacy_ref"] != existing.get("legacy_ref", ""):
        _refuse_legacy_ref_collision(legacy_collection, data["legacy_ref"])

    if not data and target is None:
        raise ToolArgumentError(
            "Aucun champ à modifier : fournissez au moins un champ."
        )

    if target is not None and not data:
        row, errors, moved = mover(
            row_id, target, from_dossier_id=stored_dossier,
            expected_etag=expected,
        )
    else:
        if target is not None:
            data["dossier_id"] = target["id"]
        row, errors = updater(row_id, data, expected_etag=expected)
        moved = target is not None
    _raise_if_stale(
        errors, tool=tool, subject=stale_subject,
        reread=lambda: getter(row_id),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))
    if target is not None and not moved:
        # The model found the row already in the target (a concurrent move
        # to the same dossier): it wrote nothing, and says so.
        return _entry_unmoved(row, kind, entity_type, entity_builder)
    return {
        "updated": True,
        "entity_type": entity_type,
        "entity": entity_builder(row),
        "moved": moved,
        "previous_dossier_id": stored_dossier if moved else None,
        # Judged on the row AS WRITTEN: a rate or a phase changed in the
        # same call is the one the warnings must speak of.
        "warnings": (_move_warnings(row, target, entity_type,
                                    phase_changed="phase" in data)
                     if moved else []),
    }


def _entry_unmoved(row: dict, kind: str, entity_type: str,
                     entity_builder) -> dict:
    """The row is already filed in the dossier asked for — nothing written."""
    return {
        "updated": True,
        "entity_type": entity_type,
        "entity": entity_builder(row),
        "moved": False,
        "previous_dossier_id": None,
        "warnings": [f"{kind} est déjà à ce dossier : rien n'a été écrit."],
    }


def _move_warnings(row: dict, target: dict, entity_type: str, *,
                   phase_changed: bool = False) -> list[str]:
    """What a billing row's move changes beyond its dossier — said, never
    silently absorbed. *row* is the row as WRITTEN."""
    out: list[str] = []
    # A non-billable time entry counts in no budget (aggregate_actuals
    # skips it): saying both budgets change would be false.
    if entity_type != "time_entry" or row.get("billable"):
        out.append(
            "Le budget des deux dossiers change : la consommation de cette "
            "ligne quitte l'ancien dossier et s'ajoute au nouveau"
            + (" (sous la phase fixée par cet appel)." if phase_changed
               else " (sa phase du litige est conservée).")
        )
    if entity_type == "time_entry":
        rate = int(row.get("rate") or 0)
        target_rate = target.get("hourly_rate")
        if isinstance(target_rate, int) and target_rate != rate:
            out.append(
                f"Le taux de l'entrée ({format_cents(rate)}/h) est conservé : "
                f"il diffère du taux du dossier de destination "
                f"({format_cents(target_rate)}/h). Corrigez rate_cents si "
                "l'entrée doit suivre le nouveau dossier."
            )
    status = target.get("status", "")
    if status in ("fermé", "archivé"):
        out.append(
            f"Le dossier de destination est « {status} » : l'entrée y est "
            "classée, et elle y sera facturée si vous le décidez."
        )
    return out


_TIME_ENTRY_TEXT = ("description", "legacy_ref")
_EXPENSE_TEXT = ("description", "legacy_ref")


def _time_entry_entity(doc: dict) -> dict:
    row = {
        "id": doc.get("id", ""),
        "dossier_id": doc.get("dossier_id", ""),
        "label": doc.get("description", ""),
        "date": date_str(_as_utc(doc.get("date"))),
        "hours": float(doc.get("hours") or 0),
        "billable": bool(doc.get("billable")),
        "invoiced": bool(doc.get("invoiced")),
        **_phase_pair(doc),
        # The etag of the row AS STORED after the write — never the one the
        # handler read before it (the next guarded edit presents this one).
        "etag": concurrency.etag_of(doc),
    }
    _money(row, "rate", doc.get("rate", 0))
    _money(row, "amount", doc.get("amount", 0))
    return row


def _expense_entity(doc: dict) -> dict:
    row = {
        "id": doc.get("id", ""),
        "dossier_id": doc.get("dossier_id", ""),
        "label": doc.get("description", ""),
        "date": date_str(_as_utc(doc.get("date"))),
        "category": doc.get("category", ""),
        "taxable": bool(doc.get("taxable")),
        "invoiced": bool(doc.get("invoiced")),
        **_phase_pair(doc),
        "etag": concurrency.etag_of(doc),
    }
    _money(row, "amount", doc.get("amount", 0))
    return row


def update_time_entry(args: dict) -> dict:
    return run_write(
        "update_time_entry", args,
        lambda: _billing_edit(
            args,
            id_key="time_entry_id", kind="Cette entrée de temps",
            entity_type="time_entry",
            getter=time_entry_model.get_time_entry_strict,
            updater=time_entry_model.update_time_entry,
            mover=time_entry_model.move_time_entry,
            text_fields=_TIME_ENTRY_TEXT,
            legacy_collection="timeentries",
            entity_builder=_time_entry_entity,
            tool="update_time_entry",
            stale_subject="Cette entrée de temps a été modifiée",
        ),
    )


def update_expense(args: dict) -> dict:
    return run_write(
        "update_expense", args,
        lambda: _billing_edit(
            args,
            id_key="expense_id", kind="Ce déboursé",
            entity_type="expense",
            getter=expense_model.get_expense_strict,
            updater=expense_model.update_expense,
            mover=expense_model.move_expense,
            text_fields=_EXPENSE_TEXT,
            legacy_collection="expenses",
            entity_builder=_expense_entity,
            tool="update_expense",
            stale_subject="Ce déboursé a été modifié",
        ),
    )


# ── 44-47. set_*_phase (+_bulk) (WRITE — reclassement de phase) ─────────
#
# The ONLY writes in the connector that pass the `invoiced` wall, and the
# reason they may is that the wall protects the invoice's MONEY figures
# while `phase`/`sous_phase` appear on NO invoice: line items are
# independent copies with no phase field, no gabarit placeholder resolves
# one, no DAV serializer emits one. They feed `budget.aggregate_actuals`,
# which counts billed work — which is precisely why a billed entry left
# unphased skews the dossier's budget-vs-actuals view.
#
# `update_time_entry` / `update_expense` keep their refusal INTACT. That is
# not timidity: their refusal is what makes their own output schemas
# (« invoiced: always false ») true, and it is what keeps a money field one
# guard away from a caller that only meant to retag.


_PHASE_NO_CODE = (
    "Aucun code de phase fourni : indiquez `phase`, `sous_phase`, ou les "
    "deux."
)


def _phase_request_rows(items: list, id_key: str) -> list[dict]:
    """One normalized request row per item, IN ORDER.

    ``reason`` set means the item is refused before anything is read — a
    blank id, no code at all, or a pair whose sub-code belongs to another
    phase. These are per-ITEM refusals on purpose: they name exactly what
    to fix and let the other rows through. The one whole-call refusal is
    the duplicate id below, because a row named twice with two codes has no
    single intended outcome to report.
    """
    rows: list[dict] = []
    for item in items:
        row_id = str((item or {}).get(id_key) or "").strip()
        row: dict[str, Any] = {
            "id": row_id, "phase": "", "sous_phase": "", "reason": None,
        }
        if not row_id:
            row["reason"] = f"`{id_key}` est requis."
            rows.append(row)
            continue
        if not (item.get("phase") or item.get("sous_phase")):
            row["reason"] = _PHASE_NO_CODE
            rows.append(row)
            continue
        try:
            # Same resolution as every other phased write: sous_phase alone
            # derives its parent, phase alone imputes to « -00 », and a
            # contradictory pair is refused BEFORE anything is written.
            row["phase"], row["sous_phase"] = _resolve_phase_pair(item)
        except ToolArgumentError as exc:
            row["reason"] = str(exc)
            rows.append(row)
            continue
        # The model validates too — but `run_write` short-circuits a dry run
        # WITHOUT calling it, so a code the schema enum happens not to cover
        # (a direct call, a widened enum) would be previewed as « applied »
        # and refused for real. Repeating the model's own check here is what
        # keeps the two answers identical.
        invalid = phases.validate_pair(row)
        if invalid:
            row["reason"] = "; ".join(invalid)
        elif not row["phase"]:
            row["reason"] = "Une phase du litige est requise."
        rows.append(row)
    return rows


def _refuse_duplicate_ids(rows: list[dict], id_key: str) -> None:
    seen: set[str] = set()
    for row in rows:
        row_id = row["id"]
        if not row_id:
            continue
        if row_id in seen:
            raise ToolArgumentError(
                f"`{id_key}` « {row_id} » figure deux fois dans le même "
                "appel. Un lot ne peut pas porter deux codes pour la même "
                "ligne : corrigez la liste et renvoyez-la."
            )
        seen.add(row_id)


def _phase_result_row(row: dict, doc: Optional[dict], outcome: str) -> dict:
    """One reported outcome. Codes echo the REQUEST when nothing was read."""
    pair = (
        _phase_pair(doc) if doc is not None
        else _phase_pair({"phase": row["phase"], "sous_phase": row["sous_phase"]})
    )
    return {
        "id": row["id"],
        "outcome": outcome,
        "reason": row["reason"],
        # null, never a default: asserting « not invoiced » about a row we
        # could not read would be inventing a fact about it.
        "dossier_id": doc.get("dossier_id", "") if doc is not None else None,
        "invoiced": bool(doc.get("invoiced")) if doc is not None else None,
        **pair,
    }


def _set_phase_impl(
    args: dict,
    *,
    id_key: str,
    entity_type: str,
    bulk_getter,
    setter,
    entity_builder,
    bulk: bool,
    tool: str,
    stale_subject: str,
) -> dict:
    """Shared body of the four reclassification tools.

    Every guard runs in the handler, ahead of the model, so a refusal names
    the offending row rather than surfacing a bare model error. The bulk
    form reports line by line in the ORDER ASKED, which is what makes a
    reclassification pass auditable against the request that produced it.

    Concurrency (plan rule 3). Every CHANGED row is compare-and-set: against
    the caller's ``expected_etag`` on the single tool when given, otherwise
    — and always on the bulk tools, which take no per-row token — against
    the etag of the row this handler has just read. A row already carrying
    the requested code is answered « unchanged » before any comparison:
    nothing can be lost by not writing, and refusing the no-op would break
    the replayability these tools promise. *tool* is the SINGLE tool's name
    (its ``etag_readers`` name the re-read in a refusal), for both forms.
    """
    if bulk:
        items = args.get("entries") or []
        if not items:
            raise ToolArgumentError(
                "`entries` doit contenir au moins une ligne."
            )
        if len(items) > PHASE_BULK_MAX:
            raise ToolArgumentError(
                f"`entries` est plafonné à {PHASE_BULK_MAX} lignes par appel "
                f"({len(items)} reçues). Découpez le lot."
            )
    else:
        items = [args]

    rows = _phase_request_rows(items, id_key)
    _refuse_duplicate_ids(rows, id_key)

    readable = [r["id"] for r in rows if r["id"] and r["reason"] is None]
    # Fails CLOSED by design (models.*.get_*_bulk propagates): degraded to
    # {} it would manufacture « introuvable » for every single row.
    fetched = bulk_getter(readable) if readable else {}

    results: list[dict] = []
    written_rows: dict[str, dict] = {}
    applied = unchanged = refused = 0
    for row in rows:
        if row["reason"] is not None:
            refused += 1
            results.append(_phase_result_row(row, None, "refused"))
            continue
        doc = fetched.get(row["id"])
        if doc is None:
            # The getters swallow a read error into a missing key, so the
            # model cannot tell « absent » from « unreadable » — and saying
            # only one of the two would be a guess.
            row["reason"] = f"Ligne introuvable ou illisible : {row['id']}."
            refused += 1
            results.append(_phase_result_row(row, None, "refused"))
            continue
        already = (doc.get("phase", ""), doc.get("sous_phase", "")) == (
            row["phase"], row["sous_phase"]
        )
        if already:
            unchanged += 1
            results.append(_phase_result_row(row, doc, "unchanged"))
            continue
        # Raises the named refusal when the single tool's caller presented
        # an etag the row no longer carries; the bulk form has none to
        # present, so it compares against its own read.
        expected = (
            _expected_etag(args, doc, tool=tool, subject=stale_subject)
            if not bulk else concurrency.etag_of(doc)
        )
        written, errors, changed = setter(
            row["id"], row["phase"], row["sous_phase"],
            expected_etag=expected,
        )
        if concurrency.is_stale(errors):
            # A write landed on this row between the read above and the
            # commit. The single tool raises the named refusal; the bulk
            # form reports it on the row and lets the others through. Only
            # WHEN is named, never the content.
            if not bulk:
                _raise_if_stale(
                    errors, tool=tool, subject=stale_subject,
                    reread=lambda: bulk_getter([row["id"]]).get(row["id"]),
                )
            row["reason"] = _stale_message(
                tool, stale_subject, None, bulk=bulk)
            refused += 1
            results.append(_phase_result_row(row, doc, "refused"))
            continue
        if errors:
            row["reason"] = "; ".join(errors)
            refused += 1
            results.append(_phase_result_row(row, doc, "refused"))
            continue
        if changed:
            applied += 1
        else:
            unchanged += 1
        written_rows[row["id"]] = written
        results.append(
            _phase_result_row(row, written, "applied" if changed else "unchanged")
        )

    warnings: list[str] = []
    if refused:
        warnings.append(
            f"{refused} ligne(s) refusée(s) — voir `reason`. Corrigez-les et "
            "renvoyez-les avec une NOUVELLE idempotency_key : rejouer la "
            "même clé rendrait ce rapport tel quel."
        )

    if not bulk:
        # The single tools raise on a refusal, like every other corrector —
        # a caller that named one row wants an error, not a report of one.
        if results[0]["outcome"] == "refused":
            raise ToolArgumentError(results[0]["reason"])
        # The entity is built from the row AS WRITTEN (the model hands back
        # the stored document, new etag included), never from the pre-write
        # read: its etag is what the next guarded edit must present, and the
        # pre-write one would be refused as stale on the very next call.
        entity_source = (
            written_rows.get(rows[0]["id"])
            or fetched.get(rows[0]["id"]) or {}
        )
        return {
            "updated": True,
            "entity_type": entity_type,
            "outcome": results[0]["outcome"],
            "entity": entity_builder(entity_source),
            "warnings": warnings,
        }

    from utils.logging_setup import log_mcp_event

    # `mcp_write` fires from the endpoint with entity_id: None — honest, a
    # batch has no single entity — so the audit trail gets its counts here.
    # COUNTS ONLY: no id list, no description, no amount.
    log_mcp_event(
        "mcp_phase_bulk", "success",
        entity_type=entity_type, requested=len(rows), applied=applied,
        unchanged=unchanged, refused=refused,
    )
    return {
        "updated": True,
        "entity_type": entity_type,
        "requested": len(rows),
        "applied": applied,
        "unchanged": unchanged,
        "refused": refused,
        "results": results,
        "warnings": warnings,
    }


# Named wrappers, not the model functions themselves: the model attribute is
# read at CALL time, so a test (or a future hot patch) that replaces it on the
# model module is honoured — a direct reference would freeze the one bound
# when this module was imported.
def _time_entries_bulk(ids):
    return time_entry_model.get_time_entries_bulk(ids)


def _set_time_entry_phase(entry_id, phase, sous_phase, **kw):
    return time_entry_model.set_time_entry_phase(entry_id, phase, sous_phase, **kw)


def _expenses_bulk(ids):
    return expense_model.get_expenses_bulk(ids)


def _set_expense_phase(expense_id, phase, sous_phase, **kw):
    return expense_model.set_expense_phase(expense_id, phase, sous_phase, **kw)


_TIME_PHASE_KW = {
    "id_key": "time_entry_id",
    "entity_type": "time_entry",
    "bulk_getter": _time_entries_bulk,
    "setter": _set_time_entry_phase,
    "entity_builder": _time_entry_entity,
    "tool": "set_time_entry_phase_bulk",
    "stale_subject": "Cette entrée de temps a été modifiée",
}
_EXPENSE_PHASE_KW = {
    "id_key": "expense_id",
    "entity_type": "expense",
    "bulk_getter": _expenses_bulk,
    "setter": _set_expense_phase,
    "entity_builder": _expense_entity,
    "tool": "set_expense_phase_bulk",
    "stale_subject": "Ce déboursé a été modifié",
}


def set_time_entry_phase_bulk(args: dict) -> dict:
    return run_write(
        "set_time_entry_phase_bulk", args,
        lambda: _set_phase_impl(args, bulk=True, **_TIME_PHASE_KW),
    )


def set_expense_phase_bulk(args: dict) -> dict:
    return run_write(
        "set_expense_phase_bulk", args,
        lambda: _set_phase_impl(args, bulk=True, **_EXPENSE_PHASE_KW),
    )


# ── 43. import_invoice (WRITE) ──────────────────────────────────────────


def import_invoice(args: dict) -> dict:
    return run_write(
        "import_invoice", args, lambda: _import_invoice_impl(args)
    )


def _import_invoice_impl(args: dict) -> dict:
    dossier_id, dossier = _resolve_write_dossier(args, required=True)
    entry_ids = list(args.get("time_entry_ids") or [])
    expense_ids = list(args.get("expense_ids") or [])
    if not entry_ids and not expense_ids:
        raise ToolArgumentError(
            "Fournissez au moins une entrée de temps (`time_entry_ids`) ou un "
            "déboursé (`expense_ids`) : une facture importée doit tracer à "
            "ses sources réelles."
        )

    invoice_number = (args.get("invoice_number") or "").strip()
    if not invoice_number:
        raise ToolArgumentError("`invoice_number` est requis.")
    when = _write_date(args, "date", required=True)
    due = _write_date(args, "due_date", required=False)

    expected_total = args.get("expected_total_cents")
    if not isinstance(expected_total, int) or isinstance(expected_total, bool):
        raise ToolArgumentError(
            "`expected_total_cents` est requis : c'est le grand total imprimé "
            "sur la facture papier, en cents."
        )

    # The client comes from the dossier, exactly as the web form does. A
    # dossier whose first client no longer resolves would otherwise produce a
    # blank address on an invoice the client already holds.
    clients = dossier.get("clients") or []
    client_id = clients[0].get("id", "") if clients else ""
    client_name = clients[0].get("name", "") if clients else ""
    billing_address = None
    if client_id:
        client_partie = partie_model.get_partie(client_id)
        if client_partie is None:
            raise ToolArgumentError(
                f"Le client du dossier ({client_id}) est introuvable : "
                "l'adresse de facturation serait vide sur une facture que le "
                "client détient déjà. Corrigez le dossier d'abord."
            )
        billing_address = invoice_model.billing_address_from(client_partie)

    # Snapshotted at creation, exactly as the web path does; only the
    # source moved to the settings/cabinet singleton.
    _cab = cabinet_dict()

    data: dict[str, Any] = {
        "dossier_id": dossier_id,
        "dossier_file_number": dossier.get("file_number", ""),
        "dossier_title": dossier.get("title", ""),
        "client_id": client_id,
        "client_name": client_name,
        "date": when,
        "gst_number": _cab.get("gst_number", ""),
        "qst_number": _cab.get("qst_number", ""),
        "created_via": "mcp",
    }
    if billing_address is not None:
        data["billing_address"] = billing_address
    if due is not None:
        data["due_date"] = due
    if "notes" in args:
        notes = str(args["notes"] or "")
        if len(notes) > 1500:
            raise ToolArgumentError(
                "`notes` dépasse 1500 caractères — il serait tronqué "
                "silencieusement à l'enregistrement."
            )
        data["notes"] = _clean_entity_text(notes, "notes")
    if "retainer_applied_cents" in args:
        retainer = int(args["retainer_applied_cents"])
        if retainer < 0:
            raise ToolArgumentError(
                "`retainer_applied_cents` ne peut pas être négatif."
            )
        data["retainer_applied"] = retainer
    if "legacy_ref" in args:
        data["legacy_ref"] = _clean_entity_text(
            str(args["legacy_ref"] or ""), "legacy_ref"
        )
        _refuse_legacy_ref_collision("invoices", data["legacy_ref"])

    adjustment = args.get("adjustment")

    # Replay the model's number guards HERE so the refusal explains itself.
    # The likeliest failure of a resumed import is a number already taken,
    # and « ce numéro est déjà attribué » is worth far more to the caller
    # than the model's own error surfacing through the envelope.
    cleaned_number, number_errors = invoice_model._clean_imported_number(
        invoice_number
    )
    if number_errors:
        raise ToolArgumentError("; ".join(number_errors))
    if invoice_model.invoice_number_exists(cleaned_number):
        raise ToolArgumentError(
            f"Le numéro de facture « {cleaned_number} » existe déjà dans "
            "Pallas Athéna. Une facture importée conserve son numéro "
            "d'origine : vérifiez s'il n'a pas déjà été repris "
            "(find_imported)."
        )
    for label, ids in (("time_entry_ids", entry_ids),
                       ("expense_ids", expense_ids)):
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ToolArgumentError(
                f"`{label}` contient des identifiants en double : "
                + ", ".join(dupes)
                + ". Chaque source ne peut être facturée qu'une fois."
            )

    # Source pre-flight: the model refuses again under require_all_sources —
    # this pass exists only to name each offender by reason, which the model
    # cannot do as richly. The model's copy is the one that protects the
    # invoice actually written (a source flipped between the two reads is
    # never RETAINED, therefore never in source_refs, therefore invisible to
    # _SourceConflictError).

    invoice, errors = invoice_model.create_invoice(
        dossier_id, entry_ids, expense_ids, data,
        invoice_number=invoice_number,
        expected_total=expected_total,
        require_all_sources=True,
        adjustment=adjustment,
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))

    n_entries = len(entry_ids)
    n_expenses = len(expense_ids)
    return {
        "created": True,
        "entity_type": "invoice",
        "entity": _import_invoice_entity(invoice, dossier_id),
        "line_count": n_entries + n_expenses + (1 if adjustment else 0),
        "warnings": [
            f"Les {n_entries} entrée(s) et {n_expenses} déboursé(s) sont "
            "maintenant marqués facturés : le connecteur ne peut plus les "
            "modifier, sauf leur phase du litige (set_time_entry_phase_bulk, "
            "set_expense_phase_bulk). Pour défaire cet import, annulez la "
            "facture (update_invoice avec status « annulée », ou dans "
            "l'application) — les entrées et déboursés redeviennent "
            "modifiables ; le numéro reste attaché à la facture annulée tant "
            "qu'elle n'est pas supprimée dans l'application — ensuite "
            "seulement, il peut être importé de nouveau.",
            "La facture est au BROUILLON : seul le juriste atteste qu'elle a "
            "été envoyée (update_invoice, brouillon → envoyée, sur sa parole, "
            "ou dans l'application) ; ensuite seulement, inscrivez le "
            "paiement à sa date historique aux registres comptables — dans "
            "l'application, ou par les outils comptables "
            "(record_admin_entry, record_trust_entry) ; cet outil "
            "n'inscrit aucun paiement —, "
            "sinon le « Journal des honoraires » l'imprime avec 0 $ reçu.",
        ],
    }


def _import_invoice_entity(invoice: dict, dossier_id: str) -> dict:
    row = {
        "id": invoice.get("id", ""),
        "dossier_id": dossier_id,
        "label": invoice.get("invoice_number", ""),
        "invoice_number": invoice.get("invoice_number", ""),
        "date": date_str(_as_utc(invoice.get("date"))),
        "status": invoice.get("status", ""),
        "legacy_ref": invoice.get("legacy_ref", ""),
    }
    for key in ("subtotal_fees", "subtotal_expenses", "subtotal",
                "gst_amount", "qst_amount", "total"):
        _money(row, key, invoice.get(key, 0))
    return row


# ── Lot 3b — BILL: preview_invoice, create_invoice, update_invoice ──────
#
# preview_invoice and create_invoice share EVERYTHING before the write: the
# selection (_invoice_selection), the invoice document (_issued_invoice_data
# → models.invoice.invoice_document_from, the ONE builder) and the model's
# plan_invoice under create_invoice's own flags (generated, every source
# required). The retired dry_run doubled every write and forced handlers to
# re-implement model guards that drifted; this preview is a separate READ
# that runs the model's computation itself, so there is nothing to drift.
# The one difference is the total the write is TOLD (expected_total_cents):
# it is what the preview reports.

_INVOICE_SUBJECT = "Cette facture a été modifiée"
_INVOICE_NOT_FOUND = (
    "Facture introuvable. Prenez son identifiant dans list_invoices."
)
# (current, target) — the promotions this connector makes (decision D3).
# « payée » → « envoyée » (reopening a hand-set payée) stays the
# application's; « annulée » is the void, never a status write.
_CONNECTOR_STATUS_MOVES = frozenset({
    ("brouillon", "envoyée"), ("envoyée", "en_retard"),
    ("en_retard", "envoyée"),
})
_INVOICE_DRAFT_ARGS = ("notes", "due_date", "refresh_billing_address")
# The YEAR COUNTER's promise (monotone: it never reissues a number) — the
# only one create_invoice can make, since every number it takes comes from
# that counter. An IMPORTED number is import_invoice's (its own warning).
_NUMBER_IS_PERMANENT = (
    "Le numéro {number} est consommé DÉFINITIVEMENT : la numérotation de "
    "l'année ne le réattribuera jamais, même si la facture est annulée."
)
# create_invoice's two kinds of failure (fixups of lot 3). A refusal the
# model is CERTAIN to have returned before any write — a refused plan, the
# first-of-year seed, a source changed during the transaction — consumed no
# number, and says so. The model's CREATE_OUTCOME_UNCERTAIN is the other
# kind: its transaction raised, and a raise out of a commit does not prove
# the invoice was not written. That one never says « no number consumed »;
# it is raised with keep_claim, so the same idempotency_key stays reserved
# to this call and a retry with it can never issue a second invoice.
_CREATE_REFUSED_SUFFIX = (
    " Aucune facture n'a été créée — aucun numéro n'a été consommé."
)
_CREATE_OUTCOME_UNCERTAIN = (
    "Issue INCERTAINE : l'enregistrement de la facture a échoué d'une façon "
    "qui ne prouve pas que rien n'a été écrit — la facture a PEUT-ÊTRE été "
    "créée, et son numéro consommé. Relisez list_invoices (ce dossier) AVANT "
    "toute nouvelle tentative : si elle y figure, elle est émise — ne la "
    "recréez pas. Sinon, réessayez avec la MÊME idempotency_key, jamais une "
    "nouvelle : cette clé reste réservée à cet appel, elle ne peut donc pas "
    "créer une seconde facture, et le refus qu'elle reçoit dit quand une "
    "clé nouvelle devient sûre."
)


def _connector_transitions(invoice: dict, *, today: date) -> list[str]:
    """The statuses update_invoice can set on *invoice* NOW — the model's
    own authority (``available_transitions``) on *today*, the caller's one
    Montréal day (``deadlines.today_mtl``), narrowed to the promotions this
    connector makes. Lateness is the model's alone (2026-11-11): « en_retard »
    only while ``invoice.is_overdue``, back to « envoyée » only while not —
    the handler keeps no clock or due-date test of its own. Judged on the
    invoice alone: a payment standing in the registers is re-read by the
    void's own transaction. An amount the model cannot read raises
    :class:`UnreadableAmount`, naming its field — never ``int()``'s error,
    which quotes the value; its callers refuse such an invoice by name
    first (2026-11-12)."""
    field = invoice_model.unreadable_transition_field(invoice)
    if field is not None:
        raise UnreadableAmount(field)
    current = invoice.get("status", "")
    out: list[str] = []
    for target in invoice_model.available_transitions(invoice, today=today):
        if target == "annulée" or (current, target) in _CONNECTOR_STATUS_MOVES:
            out.append(target)
    return out


def _invoice_date(args: dict) -> datetime:
    """The invoice date: the argument, else today in Montréal; never after
    today — an invoice dated in the future would print a false date.

    STRICTER than the model on purpose (the lawyer's decision, 2026-11-07):
    ``plan_invoice`` accepts the UTC day, a day ahead of Montréal every
    evening (``models/invoice`` docstring), while this guard keeps
    Montréal's day and its default. Aligning it with the model would widen
    a shipped write tool in place (Change Impact item 1) — a decision of its
    own, never a fix."""
    today = _today_mtl()
    when = _write_date(args, "date", required=False)
    if when is None:
        return datetime(today.year, today.month, today.day, tzinfo=timezone.utc)
    if when.date() > today:
        raise ToolArgumentError(
            f"`date` ({when.date().isoformat()}) est dans le futur : une "
            "facture porte la date de son émission ou une date passée.",
            reason="invoice_refused",
        )
    return when


def _invoice_selection(args: dict, dossier_id: str) -> tuple[list[str], list[str], bool]:
    """``(time_entry_ids, expense_ids, truncated)`` — the ONE selection rule
    of preview_invoice and create_invoice: named ids (never both named ids
    and all_unbilled, never an id twice, at most INVOICE_SOURCES_MAX in
    all), or every billable unbilled source of the dossier, oldest first.
    ``truncated`` means the dossier holds more than one invoice may carry."""
    entry_ids = list(args.get("time_entry_ids") or [])
    expense_ids = list(args.get("expense_ids") or [])
    if args.get("all_unbilled"):
        if entry_ids or expense_ids:
            raise ToolArgumentError(
                "`all_unbilled` ou des identifiants nommés — pas les deux : "
                "une sélection doit avoir UN sens."
            )
        # STRICT readers (review of lot 3b): the fail-open ones turn a read
        # error into « no unbilled time » — and the invoice would then be
        # ISSUED without it, the preview agreeing, a permanent number taken
        # for a short invoice. A failed read refuses, both for the preview
        # and for the write.
        try:
            entries = time_entry_model.get_unbilled_time_entries_strict(dossier_id)
            expenses = expense_model.get_unbilled_expenses_strict(dossier_id)
        except Exception:
            log_unexpected("mcp all_unbilled selection read failed")
            raise ToolArgumentError(
                "Les entrées de temps et les déboursés non facturés de ce "
                "dossier n'ont pas pu être lus (lecture impossible) : rien "
                "n'a été écrit. Réessayez dans un instant, ou nommez les "
                "sources.",
                reason="invoice_refused",
            )
        rows = [("t", e) for e in entries]
        rows += [("x", x) for x in expenses]
        rows.sort(key=lambda r: (_as_utc(r[1].get("date")) or _UTC_MIN,
                                 str(r[1].get("id") or "")))
        truncated = len(rows) > INVOICE_SOURCES_MAX
        rows = rows[:INVOICE_SOURCES_MAX]
        return ([str(r.get("id") or "") for k, r in rows if k == "t"],
                [str(r.get("id") or "") for k, r in rows if k == "x"],
                truncated)
    if not entry_ids and not expense_ids:
        raise ToolArgumentError(
            "Nommez au moins une entrée de temps (`time_entry_ids`) ou un "
            "déboursé (`expense_ids`), ou passez `all_unbilled` true."
        )
    for label, ids in (("time_entry_ids", entry_ids), ("expense_ids", expense_ids)):
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ToolArgumentError(
                f"`{label}` contient des identifiants en double : "
                + ", ".join(dupes)
                + ". Chaque source ne peut être facturée qu'une fois."
            )
    if len(entry_ids) + len(expense_ids) > INVOICE_SOURCES_MAX:
        raise ToolArgumentError(
            f"Au plus {INVOICE_SOURCES_MAX} sources par facture (entrées et "
            "déboursés ensemble) : partagez la facturation."
        )
    return entry_ids, expense_ids, False


def _issued_invoice_data(args: dict, dossier_id: str, dossier: dict) -> dict:
    """The invoice document's caller data — exactly the web form's
    (``routes/invoices.invoice_create``): the dossier's FIRST client and its
    billing address as on file, the firm's tax numbers from the settings
    singleton, the date and due date. A client that does not resolve, an
    address that could not be read, a tax charged under an empty number are
    the MODEL's refusals (plan_invoice / issuance_refusals), judged on this
    document for the preview and the write alike."""
    clients = dossier.get("clients") or []
    client_id = str(clients[0].get("id") or "") if clients else ""
    client_name = clients[0].get("name", "") if clients else ""
    cab = cabinet_dict()
    data: dict[str, Any] = {
        "dossier_id": dossier_id,
        "dossier_file_number": dossier.get("file_number", ""),
        "dossier_title": dossier.get("title", ""),
        "client_id": client_id,
        "client_name": client_name,
        "date": _invoice_date(args),
        "gst_number": cab.get("gst_number", ""),
        "qst_number": cab.get("qst_number", ""),
        "created_via": "mcp",
    }
    if client_id:
        client = partie_model.get_partie(client_id)
        if client is not None:
            data["billing_address"] = invoice_model.billing_address_from(client)
    due = _write_date(args, "due_date", required=False)
    if due is not None:
        data["due_date"] = due
    return data


def _issuance_warnings(dossier: dict, data: dict) -> list[str]:
    """True facts about issuing to this dossier's client — never refusals."""
    out: list[str] = []
    clients = dossier.get("clients") or []
    if len(clients) > 1:
        out.append(
            f"Le dossier compte {len(clients)} clients : la facture est "
            "adressée au PREMIER, comme dans l'application."
        )
    billing = data.get("billing_address") or {}
    if data.get("client_id") and billing.get("name") and not str(
            billing.get("street") or "").strip():
        out.append(
            "L'adresse de facturation du client n'a pas de rue : complétez "
            "sa fiche avant d'envoyer la facture (update_invoice avec "
            "refresh_billing_address la recopie sur un brouillon)."
        )
    held = (dossier.get("trust_balance_by_client") or {}).get(
        data.get("client_id") or "", 0)
    if int(held or 0) > 0:
        out.append(
            f"Le client détient {format_cents(int(held))} en fidéicommis dans "
            "ce dossier. Aucune provision n'est déduite de la facture : une "
            "provision s'applique APRÈS l'envoi, par un « paiement "
            "d'honoraires » inscrit au fidéicommis — dans l'application, ou "
            "par les outils comptables (record_trust_entry)."
        )
    if dossier.get("status") in ("fermé", "archivé"):
        out.append(
            f"Le dossier est « {dossier.get('status')} » : la facture peut "
            "néanmoins être émise."
        )
    return out


def _preview_sources(plan, entry_ids: list[str], expense_ids: list[str]) -> list[dict]:
    """One row per source asked, in the order asked — the line it becomes,
    or why it cannot be one (the model's own reason)."""
    lines = {item.get("source_id"): item for item in plan.line_items
             if item.get("source_id")}
    rows: list[dict] = []
    for kind, ids in (("time_entry", entry_ids), ("expense", expense_ids)):
        for source_id in ids:
            item = lines.get(source_id)
            reason = plan.skipped.get(source_id)
            row: dict[str, Any] = {
                "id": source_id, "kind": kind,
                "retained": item is not None and reason is None,
                "reason": reason,
                "date": None, "description": None, "hours": None,
                "taxable": None, "amount_cents": None, "amount_display": None,
            }
            if item is not None and reason is None:
                row.update({
                    "date": date_str(_as_utc(item.get("date"))),
                    "description": item.get("description", ""),
                    "hours": (float(item["hours"]) if item.get("hours") is not None
                              else None),
                    "taxable": bool(item.get("taxable", True)),
                })
                _money(row, "amount", item.get("amount", 0))
            rows.append(row)
    return rows


def preview_invoice(args: dict) -> dict:
    """READ — what create_invoice would issue. Writes nothing, allocates
    nothing: plan_invoice reads the sources and the client and returns."""
    dossier_id, dossier = _resolve_write_dossier(args, required=True)
    entry_ids, expense_ids, truncated = _invoice_selection(args, dossier_id)
    data = _issued_invoice_data(args, dossier_id, dossier)
    merged = invoice_model.invoice_document_from(data)
    plan = invoice_model.plan_invoice(
        dossier_id, entry_ids, expense_ids, merged,
        generated=True, require_all_sources=True,
    )
    refusals = list(plan.errors)
    if truncated:
        refusals.append(
            f"Plus de {INVOICE_SOURCES_MAX} sources non facturées : une "
            "facture n'en porte pas autant. Nommez les sources à facturer."
        )
    totals = plan.totals or invoice_model.compute_totals(plan.line_items)
    payload: dict[str, Any] = {
        "dossier": {
            "id": dossier_id,
            "file_number": dossier.get("file_number", "") or "",
            "title": dossier.get("title", "") or "",
            "status": dossier.get("status", "") or "",
        },
        "client": {"id": data.get("client_id", ""),
                   "name": data.get("client_name", "") or ""},
        "sources": _preview_sources(plan, entry_ids, expense_ids),
        "line_count": len(plan.line_items),
        # The dates create_invoice would store — the due date is the plan's
        # (the given one, else date + 1 calendar month), None when the plan
        # refused before judging the date.
        "date": date_str(_as_utc(data.get("date"))),
        "due_date": date_str(_as_utc(plan.due_date)),
        "number_prefix": f"{_today_mtl().strftime('%Y')}-F",
        "ready": not refusals and bool(plan.line_items),
        "refusals": refusals,
        "warnings": list(plan.warnings) + _issuance_warnings(dossier, data),
        "truncated": truncated,
    }
    for key in ("subtotal_fees", "subtotal_expenses", "subtotal",
                "gst_amount", "qst_amount", "total"):
        _money(payload, key, totals.get(key, 0))
    return payload


def _invoice_write_entity(invoice: dict, **extra: Any) -> dict:
    row: dict[str, Any] = {
        "id": invoice.get("id", ""),
        "dossier_id": invoice.get("dossier_id", ""),
        "dossier_file_number": invoice.get("dossier_file_number", "") or "",
        "label": invoice.get("invoice_number", "") or "",
        "invoice_number": invoice.get("invoice_number", "") or "",
        "date": date_str(_as_utc(invoice.get("date"))),
        "due_date": date_str(_as_utc(invoice.get("due_date"))),
        "status": invoice.get("status", ""),
        "status_label": invoice_model.STATUS_LABELS.get(
            invoice.get("status", ""), invoice.get("status", "")),
        # The invoice AS STORED after this write — the next edit's etag.
        "etag": concurrency.etag_of(invoice),
    }
    _money(row, "total", invoice.get("total", 0))
    _money(row, "amount_due", invoice.get("amount_due", 0))
    row.update(extra)
    return row


def create_invoice(args: dict) -> dict:
    return run_write("create_invoice", args, lambda: _create_invoice_impl(args))


def _create_invoice_impl(args: dict) -> dict:
    dossier_id, dossier = _resolve_write_dossier(args, required=True)
    entry_ids, expense_ids, truncated = _invoice_selection(args, dossier_id)
    if truncated:
        raise ToolArgumentError(
            f"Plus de {INVOICE_SOURCES_MAX} sources non facturées : une "
            "facture n'en porte pas autant. Nommez les sources à facturer "
            "(preview_invoice les liste). Aucune facture n'a été créée.",
            reason="invoice_refused",
        )
    expected_total = args.get("expected_total_cents")
    if not isinstance(expected_total, int) or isinstance(expected_total, bool):
        raise ToolArgumentError(
            "`expected_total_cents` est requis : le total_cents que "
            "preview_invoice a rendu pour cette même sélection."
        )
    data = _issued_invoice_data(args, dossier_id, dossier)
    if "notes" in args:
        data["notes"] = _clean_entity_text(
            str(args["notes"] or ""), "notes", INVOICE_NOTES_MAX_CHARS)

    invoice, errors = invoice_model.create_invoice(
        dossier_id, entry_ids, expense_ids, data,
        expected_total=expected_total,
        require_all_sources=True,
    )
    if invoice_model.CREATE_OUTCOME_UNCERTAIN in errors:
        raise ToolArgumentError(
            _CREATE_OUTCOME_UNCERTAIN, reason="invoice_outcome_uncertain",
            keep_claim=True,
        )
    if errors:
        raise ToolArgumentError(
            "; ".join(errors) + _CREATE_REFUSED_SUFFIX,
            reason="invoice_refused",
        )

    # ── Committed: nothing below may refuse. ───────────────────────────
    number = invoice.get("invoice_number", "")
    warnings = [
        _NUMBER_IS_PERMANENT.format(number=number),
        f"La facture est au BROUILLON : rien n'a été envoyé au client. Ses "
        f"{len(entry_ids)} entrée(s) et {len(expense_ids)} déboursé(s) sont "
        "maintenant facturés et figés (sauf leur phase du litige) ; "
        "l'annulation (update_invoice, status « annulée ») les libère.",
    ]
    year_warning = invoice_model.number_year_warning(invoice.get("date"), number)
    if year_warning:
        warnings.append(year_warning)
    warnings += _issuance_warnings(dossier, data)
    entity = _invoice_write_entity(invoice)
    for key in ("subtotal_fees", "subtotal_expenses", "subtotal",
                "gst_amount", "qst_amount"):
        _money(entity, key, invoice.get(key, 0))
    return {
        "created": True,
        "entity_type": "invoice",
        "entity": entity,
        "line_count": len(entry_ids) + len(expense_ids),
        "source_ids": {"time_entry_ids": list(entry_ids),
                       "expense_ids": list(expense_ids)},
        "warnings": warnings,
    }


def _stale_invoice(args: dict, invoice: dict) -> str:
    """The caller's expected_etag, compared with the handler's read — a
    stale one refused HERE, naming when the invoice last changed."""
    wanted = str(args.get("expected_etag") or "")
    if wanted != concurrency.etag_of(invoice):
        raise _stale_refusal("update_invoice", _INVOICE_SUBJECT, invoice)
    return wanted


def _raise_invoice_errors(errors: list[str], invoice_id: str) -> None:
    _raise_if_stale(
        errors, tool="update_invoice", subject=_INVOICE_SUBJECT,
        reread=lambda: invoice_model.get_invoice(invoice_id),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors), reason="invoice_refused")


def _note_on_file(invoice_id: str) -> Optional[bool]:
    """Whether a note d'honoraires of this invoice is filed — None when the
    lookup failed (a warning is then simply omitted, never guessed). A
    credit note (lot 3d) carries the same invoice link: its own tag sets it
    apart, and every other document of the link counts, as it always did."""
    try:
        return any(
            document_model.CREDIT_NOTE_TAG not in (doc.get("tags") or [])
            for doc in document_model.find_generated_for_invoice(invoice_id))
    except Exception:
        return None


def update_invoice(args: dict) -> dict:
    return run_write("update_invoice", args, lambda: _update_invoice_impl(args))


def _update_invoice_impl(args: dict) -> dict:
    invoice_id = str(args.get("invoice_id") or "").strip()
    if not document_model.is_addressable_id(invoice_id):
        raise ToolArgumentError(_INVOICE_NOT_FOUND)
    invoice = _read_for_write(
        invoice_model.get_invoice_strict, invoice_id,
        unreadable="La facture n'a pas pu être lue — réessayez. Rien n'a "
                   "été écrit.")
    if invoice is None:
        raise ToolArgumentError(_INVOICE_NOT_FOUND)
    if "expected_etag" not in args:
        # Required (plan rule 3): an invoice change is judged on the
        # version the caller READ — there is no own-read fallback here.
        raise ToolArgumentError(
            "`expected_etag` est requis : l'etag de la facture lue par "
            "get_invoice. Rien n'a été écrit."
        )
    status = args.get("status")
    draft_keys = [k for k in _INVOICE_DRAFT_ARGS if k in args]
    if status and draft_keys:
        raise ToolArgumentError(
            "Une modification par appel : un changement de statut ("
            "`status`) OU la correction d'un brouillon ("
            + ", ".join(f"`{k}`" for k in draft_keys) + "), pas les deux."
        )
    if "void_reason" in args and status != "annulée":
        raise ToolArgumentError(
            "`void_reason` n'accompagne que `status` « annulée »."
        )
    if status == "annulée":
        return _void_invoice(args, invoice)
    if status:
        return _set_invoice_status(args, invoice, status)
    if not draft_keys:
        raise ToolArgumentError(
            "Aucune modification demandée : `status`, ou un champ de "
            "brouillon (notes, due_date, refresh_billing_address)."
        )
    return _edit_invoice_draft(args, invoice)


def _invoice_edit_payload(
    mode: str, invoice: dict, *, previous_status: str, applied: bool,
    changed: Optional[list[str]] = None, report: Optional[dict] = None,
    warnings: Optional[list[str]] = None,
) -> dict:
    report = report or {}
    entity = _invoice_write_entity(
        invoice,
        previous_status=previous_status,
        void_reason=(str(invoice.get("void_reason") or "")
                     if invoice.get("status") == "annulée" else None),
    )
    # Built AFTER the commit on every applied path: each amount read here
    # fails field-only (_money, _invoice_balance, _connector_transitions),
    # never quoting the stored value into run_write's post-commit traceback
    # (2026-11-12). Every path refuses such an invoice by name BEFORE its
    # write — the model's status door, or _refuse_unreadable_amount.
    _money(entity, "amount_paid", invoice.get("amount_paid", 0))
    _money(entity, "balance", _invoice_balance(invoice))
    return {
        "updated": True,
        "mode": mode,
        "outcome": "applied" if applied else "unchanged",
        "entity_type": "invoice",
        "entity": entity,
        "changed_fields": list(changed or []),
        "released_time_entry_ids": list(report.get("released_time_entry_ids") or []),
        "released_expense_ids": list(report.get("released_expense_ids") or []),
        "foreign_source_ids": list(report.get("foreign_source_ids") or []),
        "missing_source_ids": list(report.get("missing_source_ids") or []),
        "connector_transitions": _connector_transitions(
            invoice, today=deadlines.today_mtl()),
        "warnings": list(warnings or []),
    }


def _settled_by_radiation(invoice: dict) -> bool:
    """Whether a standing radiation settles *invoice* (lot 3a) — only to
    choose the wording of a refusal the handler makes anyway: a radiation
    is cancelled by the lawyer alone, in the application (the connector
    reaches neither write-off door — mcp/disclosure). An array the model
    cannot read reads False here: the refusal stands, in its other words."""
    try:
        return bool(invoice_model.standing_write_offs(invoice))
    except invoice_model.WriteOffsUnreadable:
        return False


def _set_invoice_status(args: dict, invoice: dict, target: str) -> dict:
    invoice_id = invoice.get("id") or args["invoice_id"]
    current = invoice.get("status", "")
    if current == target:
        # Before the etag: a replay of a promotion that succeeded is a
        # no-op, never a false conflict. Its answer reads the amounts: an
        # invoice whose balance cannot be read is refused by name instead
        # of int()'s raw error, which quoted the value (2026-11-12).
        _refuse_unreadable_amount(invoice, _UNREADABLE_WRITE)
        return _invoice_edit_payload(
            "status", invoice, previous_status=current, applied=False,
            warnings=[f"La facture est déjà « {current} » : rien n'a été "
                      "écrit."])
    if (current, target) not in _CONNECTOR_STATUS_MOVES:
        if current == "payée" and _settled_by_radiation(invoice):
            message = (
                "Cette facture est « payée » : une radiation l'a soldée. Le "
                "connecteur n'annule jamais une radiation : seul l'avocat le "
                "fait, dans l'application (« Annuler la radiation ») — la "
                "facture se rouvrira d'elle-même."
            )
        elif current == "payée":
            message = (
                "Cette facture est « payée ». Le connecteur ne rouvre pas "
                "une facture payée : si un encaissement l'a soldée, "
                "contre-passez son écriture au registre (dans "
                "l'application, ou par les outils comptables : "
                "reverse_register_entry) — elle se rouvrira d'elle-même."
            )
        elif current == "annulée":
            message = "Cette facture est annulée : son statut ne change plus."
        elif current == "brouillon":
            message = (
                "Un brouillon passe d'abord à « envoyée » ; « en_retard » ne "
                "s'applique qu'à une facture envoyée."
            )
        else:
            message = (
                f"Transition de « {current} » vers « {target} » non "
                "permise ici."
            )
        raise ToolArgumentError(message, reason="invoice_refused")
    # Lateness — « en_retard » only while overdue, « envoyée » again only
    # while not — is judged by the MODEL, inside its transaction, on its own
    # Montréal day; its refusal names the day lateness begins. So is an
    # amount it cannot read, by name (montant_illisible) — since 2026-11-12
    # the send's too —, so a committed move's answer reads every amount.
    wanted = _stale_invoice(args, invoice)
    written, errors = invoice_model.update_status_report(
        invoice_id, target, expected_etag=wanted)
    _raise_invoice_errors(errors, invoice_id)

    # ── Committed: nothing below may refuse. ───────────────────────────
    warnings: list[str] = []
    if current == "brouillon":
        warnings.append(
            "Rien n'a été envoyé au client : la facture est MARQUÉE envoyée. "
            "Seule une annulation défait ce statut. Elle compte désormais "
            "dans les comptes à recevoir, et son encaissement se saisit dans "
            "l'application."
        )
        if _note_on_file(invoice_id) is False:
            warnings.append(
                "Aucune note d'honoraires n'a encore été générée pour cette "
                "facture (create_document, source invoice_note)."
            )
        for amount_key, number_key, label in (
            ("gst_amount", "gst_number", "TPS"),
            ("qst_amount", "qst_number", "TVQ"),
        ):
            # Field-only on failure (_cents): after the commit, a traceback
            # never quotes a stored amount (2026-11-12).
            if _cents(amount_key, written.get(amount_key)) > 0 and not str(
                    written.get(number_key) or "").strip():
                warnings.append(
                    f"La facture porte la {label} sans numéro d'inscription "
                    f"{label} : elle a été émise avant que le numéro soit "
                    "saisi dans « Paramètres »."
                )
    return _invoice_edit_payload(
        "status", written, previous_status=current, applied=True,
        warnings=warnings)


def _void_invoice(args: dict, invoice: dict) -> dict:
    invoice_id = invoice.get("id") or args["invoice_id"]
    current = invoice.get("status", "")
    if "void_reason" not in args:
        raise ToolArgumentError(
            "`void_reason` est requis pour annuler une facture : il est "
            "conservé sur la facture."
        )
    reason = str(args.get("void_reason") or "").strip()
    if not reason:
        raise ToolArgumentError("`void_reason` ne peut pas être vide.")
    reason_errors = invoice_model.invalid_void_reason(reason)
    if reason_errors:
        raise ToolArgumentError("; ".join(reason_errors))
    if current == "annulée":
        # Its answer reads the amounts: refused by name if it cannot
        # (2026-11-12), as every same-status call.
        _refuse_unreadable_amount(invoice, _UNREADABLE_WRITE)
        return _invoice_edit_payload(
            "void", invoice, previous_status=current, applied=False,
            warnings=["La facture est déjà annulée : rien n'a été écrit."])
    if current == "payée" and _settled_by_radiation(invoice):
        raise ToolArgumentError(
            "Cette facture est soldée par une radiation : seul l'avocat "
            "l'annule, dans l'application (« Annuler la radiation »), avant "
            "toute annulation de la facture. Rien n'a été annulé.",
            reason="invoice_refused")
    if current == "payée":
        raise ToolArgumentError(
            "Cette facture est payée : contre-passez d'abord l'écriture "
            "qui l'a soldée (dans l'application, ou par les outils "
            "comptables : reverse_register_entry). Rien n'a été "
            "annulé.", reason="invoice_refused")
    wanted = _stale_invoice(args, invoice)
    # The answer reads the balance, strictly; the void's own rule
    # (invoice.unreadable_transition_field) reads only what its judgment
    # needs — never a brouillon's amount_due, and a brouillon's None or
    # empty amount_paid as no payment. Refused here by name, before any
    # write — never a void committed whose answer then fails (2026-11-12).
    _refuse_unreadable_amount(invoice, _UNREADABLE_WRITE)
    report, errors = invoice_model.void_invoice_report(
        invoice_id, expected_etag=wanted, reason=reason)
    _raise_invoice_errors(errors, invoice_id)

    # ── Committed: nothing below may refuse. ───────────────────────────
    written = report["invoice"]
    number = written.get("invoice_number", "")
    warnings = [
        # « Never reassigned » is the YEAR COUNTER's promise. A number the
        # previous system issued (import_invoice) is another matter: it is
        # free again once the lawyer deletes the voided invoice in the
        # application — so the sentence says which promise it makes.
        f"Le numéro {number} reste attaché à la facture annulée : la "
        "numérotation de l'année ne le réattribue jamais ; un numéro REPRIS "
        "de l'ancien système (import_invoice) ne peut être importé de "
        "nouveau qu'une fois la facture annulée supprimée dans "
        "l'application.",
    ]
    released = (len(report.get("released_time_entry_ids") or [])
                + len(report.get("released_expense_ids") or []))
    if released:
        warnings.append(
            f"{released} source(s) redeviennent non facturées : modifiables, "
            "et facturables de nouveau."
        )
    if report.get("foreign_source_ids"):
        warnings.append(
            f"{len(report['foreign_source_ids'])} source(s) sont portées par "
            "une AUTRE facture depuis : elles n'ont pas été touchées."
        )
    if report.get("missing_source_ids"):
        warnings.append(
            f"{len(report['missing_source_ids'])} source(s) n'existent plus : "
            "rien à libérer pour elles."
        )
    if _note_on_file(invoice_id):
        warnings.append(
            "La note d'honoraires déjà générée reste classée au dossier : "
            "elle ne correspond plus à une facture en vigueur."
        )
    return _invoice_edit_payload(
        "void", written, previous_status=current, applied=True,
        report=report, warnings=warnings)


def _edit_invoice_draft(args: dict, invoice: dict) -> dict:
    invoice_id = invoice.get("id") or args["invoice_id"]
    refusal = invoice_model.draft_edit_refusal(invoice)
    if refusal:
        raise ToolArgumentError(refusal, reason="invoice_refused")
    changes: dict[str, Any] = {}
    if "notes" in args:
        changes["notes"] = str(args["notes"] if args["notes"] is not None
                               else "")
    if "due_date" in args:
        due = _write_date(args, "due_date", required=True)
        changes["due_date"] = due
    refresh = bool(args.get("refresh_billing_address"))
    if not changes and not refresh:
        raise ToolArgumentError(
            "Aucune modification demandée : refresh_billing_address false ne "
            "change rien."
        )
    # The correction reads no amount, but its answer does: an invoice whose
    # balance cannot be read is refused by name, before any write — never a
    # correction committed whose answer then fails (2026-11-12).
    _refuse_unreadable_amount(invoice, _UNREADABLE_WRITE)
    doc, errors, changed = invoice_model.update_invoice_draft(
        invoice_id, changes,
        expected_etag=str(args.get("expected_etag") or ""),
        refresh_billing_address=refresh,
    )
    _raise_invoice_errors(errors, invoice_id)
    warnings: list[str] = []
    if not changed:
        warnings.append("Les valeurs demandées sont déjà celles du brouillon : "
                        "rien n'a été écrit.")
    elif _note_on_file(invoice_id):
        warnings.append(
            "Une note d'honoraires générée avant cette correction ne la "
            "reflète pas : générez-la de nouveau (create_document, source "
            "invoice_note)."
        )
    return _invoice_edit_payload(
        "draft", doc, previous_status=invoice.get("status", ""),
        applied=bool(changed), changed=changed, warnings=warnings)


# ── Lot 3b — BILL: get_budget, create_budget_version ────────────────────
#
# A budget is APPEND-ONLY (models/budget): a « change » is a new version,
# and the version in force is the reference the client was quoted. Both
# tools read the history through the STRICT reader — « no budget » and
# « unreadable » are different answers, and a new version is based on it.

_BUDGET_READ_ERROR = (
    "Les versions du budget de ce dossier n'ont pas pu être lues — lecture "
    "impossible. Rien n'a été écrit : réessayez dans un instant."
)
_BUDGET_ACTUALS_READ_ERROR = (
    "Le temps et les déboursés de ce dossier n'ont pas pu être lus — "
    "lecture impossible : la consommation du budget ne peut pas être "
    "établie. Réessayez dans un instant."
)


def _budget_line_rows(budget: dict) -> list[dict]:
    rate = int(budget.get("hourly_rate") or 0)
    rows: list[dict] = []
    for line in sorted(budget.get("lines") or [],
                       key=lambda l: str(l.get("sous_phase") or "")):
        code = str(line.get("sous_phase") or "")
        hours = float(line.get("hours") or 0)
        phase = phases.phase_of(code)
        row: dict[str, Any] = {
            "sous_phase": code,
            "phase": phase,
            "phase_label": phases.PHASE_LABELS.get(phase, ""),
            "sous_phase_label": phases.SOUS_PHASE_LABELS.get(code, ""),
            "hours": hours,
        }
        _money(row, "frais", int(line.get("frais_cents") or 0))
        _money(row, "fees", budget_math.line_fees_cents(hours, rate))
        rows.append(row)
    return rows


def _budget_version_row(budget: dict) -> dict:
    totals = budget_math.budget_totals(budget)
    row: dict[str, Any] = {
        "id": budget.get("id", ""),
        "dossier_id": budget.get("dossier_id", ""),
        "version": int(budget.get("version") or 0),
        "note": str(budget.get("note") or ""),
        "lines": _budget_line_rows(budget),
        "totals": {"hours": totals["hours"]},
        **_stamps(budget),
    }
    _money(row, "hourly_rate", int(budget.get("hourly_rate") or 0))
    for key in ("fees", "frais", "total"):
        _money(row["totals"], key, totals[f"{key}_cents"])
    return row


def _budget_view_payload(view: dict) -> dict:
    rows = []
    for r in view.get("rows") or []:
        row: dict[str, Any] = {
            "phase": r.get("phase", ""),
            "libelle": r.get("libelle", ""),
            "budget_hours": float(r.get("budget_hours") or 0),
            "actual_hours": float(r.get("actual_hours") or 0),
            "pct": r.get("pct"),
            "level": r.get("level", "none"),
        }
        _money(row, "budget", r.get("budget_cents", 0))
        _money(row, "actual", r.get("actual_cents", 0))
        _money(row, "ecart", r.get("ecart_cents", 0))
        rows.append(row)
    out: dict[str, Any] = {"rows": rows, "pct": view.get("pct"),
                           "level": view.get("level", "none")}
    _money(out, "unphased", (view.get("unphased") or {}).get("total_cents", 0))
    _money(out, "budget_total", view.get("budget_total_cents", 0))
    _money(out, "actual_total", view.get("actual_total_cents", 0))
    return out


def _budget_versions(dossier_id: str) -> list[dict]:
    try:
        return budget_model.list_budget_versions_strict(dossier_id)
    except Exception:
        raise ToolArgumentError(_BUDGET_READ_ERROR)


def get_budget(args: dict) -> dict:
    """READ — the budget in force, budget vs actuals, and the history."""
    dossier_id = str(args.get("dossier_id") or "").strip()
    if not dossier_id or dossier_model.get_dossier(dossier_id) is None:
        raise ToolArgumentError(
            f"Dossier introuvable : {dossier_id or '(vide)'}. Utilisez "
            "list_dossiers pour obtenir un dossier_id valide."
        )
    versions = _budget_versions(dossier_id)
    latest = versions[0] if versions else None
    # STRICT readers (review of lot 3b): read fail-open, an outage showed no
    # consumption — every phase « ok », the 80 % alert, the deontological
    # trigger this view exists for, silently gone. A failed read refuses.
    try:
        entries = time_entry_model.list_time_entries_strict(dossier_id)
        expenses = expense_model.list_expenses_strict(dossier_id)
    except Exception:
        log_unexpected("mcp get_budget actuals read failed")
        raise ToolArgumentError(_BUDGET_ACTUALS_READ_ERROR)
    actuals = budget_model.aggregate_actuals(entries, expenses)
    view = budget_model.build_budget_view(latest, actuals)
    shown = versions[:BUDGET_HISTORY_MAX] if args.get("include_history", True) else []
    history = []
    for b in shown:
        row: dict[str, Any] = {"id": b.get("id", ""),
                               "version": int(b.get("version") or 0),
                               **_stamps(b)}
        _money(row, "total", budget_math.budget_totals(b)["total_cents"])
        history.append(row)
    return {
        "dossier_id": dossier_id,
        "has_budget": latest is not None,
        "base_version": int(latest.get("version") or 0) if latest else 0,
        "latest": _budget_version_row(latest) if latest else None,
        "versions": history,
        "truncated": len(versions) > len(shown),
        "view": _budget_view_payload(view),
    }


def _clean_budget_hours(raw: Any, code: str) -> float:
    """Budget hours at two decimals — finer is REFUSED, never rounded (the
    _clean_hours rule; zero is legitimate here: it removes a line)."""
    try:
        hours = float(raw or 0)
    except (TypeError, ValueError):
        raise ToolArgumentError(f"Heures invalides sur la ligne « {code} ».")
    if hours < 0:
        raise ToolArgumentError(f"Heures négatives sur la ligne « {code} ».")
    if abs(round(hours, 2) - hours) > 1e-9:
        raise ToolArgumentError(
            f"Ligne « {code} » : {hours} h porte plus de deux décimales — "
            "donnez la valeur au centième."
        )
    return round(hours, 2)


def create_budget_version(args: dict) -> dict:
    return run_write("create_budget_version", args,
                     lambda: _create_budget_version_impl(args))


def _create_budget_version_impl(args: dict) -> dict:
    dossier_id, dossier = _resolve_write_dossier(args, required=True)
    base_version = args.get("base_version")
    if not isinstance(base_version, int) or isinstance(base_version, bool):
        raise ToolArgumentError(
            "`base_version` est requis : la base_version que get_budget rend "
            "(0 quand le dossier n'a pas encore de budget)."
        )
    mode = args.get("mode")
    if mode not in ("replace", "merge"):
        raise ToolArgumentError("`mode` doit valoir replace ou merge.")

    # {sub-code: {"hours"?, "frais"?}} — by PRESENCE (review of lot 3b): in
    # merge mode a value the line does not name keeps the stored one. Read
    # as 0 it silently zeroed a quoted figure — a line sent to raise the
    # hours dropped the phase's frais from the client's estimate — and a
    # line naming only its sub-code REMOVED it.
    requested: dict[str, dict[str, Any]] = {}
    for line in args.get("lines") or []:
        code = str(line.get("sous_phase") or "")
        if code in requested:
            raise ToolArgumentError(
                f"Sous-code en double dans `lines` : « {code} »."
            )
        named: dict[str, Any] = {}
        if "hours" in line:
            named["hours"] = _clean_budget_hours(line.get("hours"), code)
        if "frais_cents" in line:
            named["frais"] = int(line.get("frais_cents") or 0)
        if not named:
            raise ToolArgumentError(
                f"Ligne « {code} » : donnez `hours` ou `frais_cents` — une "
                "ligne qui ne nomme aucun chiffre ne dit rien."
            )
        requested[code] = named

    versions = _budget_versions(dossier_id)
    latest = versions[0] if versions else None
    current = int(latest.get("version") or 0) if latest else 0
    stored = {
        str(l.get("sous_phase") or ""): (round(float(l.get("hours") or 0), 2),
                                         int(l.get("frais_cents") or 0))
        for l in (latest or {}).get("lines") or []
    }
    if mode == "replace":
        # The lines ARE the budget: a value a line omits is 0.
        result = {}
        for code, named in requested.items():
            value = (named.get("hours", 0.0), named.get("frais", 0))
            if value != (0.0, 0):
                result[code] = value
    else:
        result = dict(stored)
        for code, named in requested.items():
            base = stored.get(code, (0.0, 0))
            value = (named.get("hours", base[0]), named.get("frais", base[1]))
            if value == (0.0, 0):
                result.pop(code, None)
            else:
                result[code] = value
    if not result:
        raise ToolArgumentError(
            "Le budget doit garder au moins une ligne non nulle."
        )

    if "hourly_rate_cents" in args:
        rate = int(args["hourly_rate_cents"])
    elif latest is not None:
        rate = int(latest.get("hourly_rate") or 0)
    else:
        rate = int(dossier.get("hourly_rate") or 0)
    if "note" in args:
        note = _clean_entity_text(str(args["note"] or ""), "note",
                                  BUDGET_NOTE_MAX_CHARS)
    else:
        note = str((latest or {}).get("note") or "")

    # Before the base check: a replay of a version already recorded is a
    # no-op, never a false conflict.
    if (latest is not None and result == stored
            and rate == int(latest.get("hourly_rate") or 0)
            and note == str(latest.get("note") or "")):
        return _budget_write_payload(
            latest, created=False, stored=stored, result=result,
            warnings=["Identique à la version en vigueur (v"
                      f"{current}) : rien n'a été écrit."])
    if base_version != current:
        raise ToolArgumentError(
            f"La version en vigueur de ce budget est la v{current}, pas la "
            f"v{base_version} : une version a été enregistrée depuis votre "
            "lecture. Rien n'a été écrit — relisez get_budget, puis refaites "
            "la version sur la version actuelle.",
            reason="budget_version_conflict",
        )
    doc, errors = budget_model.create_budget(
        {"dossier_id": dossier_id, "hourly_rate": rate, "note": note,
         "lines": [{"sous_phase": c, "hours": h, "frais_cents": f}
                   for c, (h, f) in sorted(result.items())]},
        base_version=base_version,
    )
    if errors and budget_model.is_version_conflict(errors):
        raise ToolArgumentError(
            "Une version plus récente de ce budget a été enregistrée pendant "
            "cet appel. Rien n'a été écrit — relisez get_budget, puis "
            "refaites la version sur la version actuelle.",
            reason="budget_version_conflict",
        )
    if errors:
        raise ToolArgumentError("; ".join(errors))

    # ── Committed: nothing below may refuse. ───────────────────────────
    try:
        log_dossier_event(
            "budget_saved", dossier_id, budget_id=doc["id"],
            version=doc["version"], line_count=len(doc["lines"]), via="mcp",
        )
    except Exception:
        log_unexpected("mcp budget logging failed")
    warnings = [
        f"La v{doc['version']} devient le budget de référence : son "
        "« Estimation » est un document remis au CLIENT. Les versions "
        "antérieures restent conservées et consultables.",
    ]
    removed = sorted(set(stored) - set(result))
    if removed:
        warnings.append(
            "Lignes retirées par rapport à la version précédente : "
            + ", ".join(removed) + "."
        )
    dossier_rate = dossier.get("hourly_rate")
    if isinstance(dossier_rate, int) and dossier_rate != rate:
        warnings.append(
            f"Le taux de cette version ({format_cents(rate)}/h) diffère du "
            f"taux du dossier ({format_cents(dossier_rate)}/h)."
        )
    return _budget_write_payload(doc, created=True, stored=stored,
                                 result=result, warnings=warnings)


def _budget_write_payload(
    budget: dict, *, created: bool, stored: dict, result: dict,
    warnings: list[str],
) -> dict:
    common = set(stored) & set(result)
    return {
        "created": created,
        "outcome": "created" if created else "unchanged",
        "entity_type": "budget",
        "entity": {
            "id": budget.get("id", ""),
            "dossier_id": budget.get("dossier_id", ""),
            "label": f"v{int(budget.get('version') or 0)}",
            "version": int(budget.get("version") or 0),
        },
        "budget": _budget_version_row(budget),
        "diff": {
            "added": sorted(set(result) - set(stored)) if created else [],
            "changed": sorted(c for c in common if stored[c] != result[c])
            if created else [],
            "removed": sorted(set(stored) - set(result)) if created else [],
        },
        "warnings": warnings,
    }


# ── 39. create_dossier (WRITE) ──────────────────────────────────────────


def create_dossier(args: dict) -> dict:
    return run_write(
        "create_dossier", args, lambda: _create_dossier_impl(args)
    )


def _create_dossier_impl(args: dict) -> dict:
    file_number = _clean_entity_text(args.get("file_number") or "", "file_number")
    title = _clean_entity_text(args.get("title") or "", "title")
    if not file_number:
        raise ToolArgumentError("`file_number` est requis.")
    if not title:
        raise ToolArgumentError("`title` est requis.")

    clients = _resolve_party_entries(args.get("clients"), "clients")
    if not clients:
        raise ToolArgumentError(
            "`clients` est requis et doit contenir au moins une partie."
        )
    opposing = _resolve_party_entries(
        args.get("opposing_parties"), "opposing_parties"
    )
    both = {c["id"] for c in clients} & {p["id"] for p in opposing}
    if both:
        raise ToolArgumentError(
            "Ces parties figurent à la fois comme client et comme partie "
            "adverse : " + ", ".join(sorted(both))
        )

    # Fail CLOSED. get_dossier_by_file_number RAISES on a query failure
    # precisely so this pre-check cannot read « absent » out of an outage and
    # mint a duplicate nothing can delete.
    if dossier_model.get_dossier_by_file_number(file_number) is not None:
        raise ToolArgumentError(
            f"Le numéro de dossier « {file_number} » existe déjà. Utilisez "
            "get_dossier pour le retrouver."
        )
    _refuse_legacy_ref_collision("dossiers", (args.get("legacy_ref") or "").strip())

    data: dict[str, Any] = {
        "file_number": file_number,
        "title": title,
        "clients": clients,
        "opposing_parties": opposing,
        "created_via": "mcp",
    }
    data.update(_dossier_field_updates(args))
    for key in ("forum_type", "forum", "district_judiciaire", "legacy_ref"):
        if key in args:
            data[key] = _clean_entity_text(str(args[key] or ""), key)
    if "status" in args:
        data["status"] = args["status"]
    for key in ("opened_date", "closed_date"):
        when = _write_date(args, key, required=False)
        if when is not None:
            data[key] = when

    if data.get("court_file_number") and (
        data.get("forum_type", "judiciaire") == "judiciaire"
    ):
        data.update(_derive_court_metadata(data["court_file_number"]))

    # normalize_forum is called by the ROUTE, never by the model. Skipping it
    # stores an inconsistent forum block — a préjudiciaire dossier without its
    # « Préjudiciaire » file number, so {{dossier.numero_cour}} fills blank.
    before = dict(data)
    dossier_model.normalize_forum(data)
    warnings = _forum_warnings(before, data)


    dossier, errors = dossier_model.create_dossier(data)
    if errors:
        raise ToolArgumentError("; ".join(errors))
    # ── Committed: nothing below may refuse. ───────────────────────────
    warnings.extend(_default_tree_warnings(dossier.get("id") or ""))
    warnings.extend(_ouverture_protocol_warnings(dossier))
    warnings.extend(_prescription_warnings(dossier, data))
    if dossier.get("status") in ("fermé", "archivé"):
        warnings.append(
            f"Le dossier est créé « {dossier.get('status')} » : sa collection "
            "n'est pas annoncée à DavX5. C'est voulu pour une reprise "
            "historique — il n'y a rien à purger, la collection n'a jamais "
            "existé."
        )
    return _dossier_write_result(
        dossier, verb="created", warnings=warnings
    )


_DEFAULT_TREE_FAILED = (
    "L'arborescence de classement par défaut n'a pas pu être créée : le "
    "dossier, lui, est bien créé — ne le recréez pas. Le juriste la crée "
    "depuis l'onglet Fichiers du dossier "
    f"(« {folder_model.DEFAULT_TREE_BUTTON} ») ; « Projets », « Factures » "
    "et « Reçus du portail » seront de toute façon créés au premier "
    "document qui y va."
)


def _default_tree_warnings(dossier_id: str) -> list[str]:
    """Give a dossier the connector just CREATED its default filing tree
    (``models.folder.ensure_default_tree`` — the eighteen folders; the
    engine emits its own events). Best effort, by construction: the dossier
    is COMMITTED, so a tree that could not be written is a WARNING — never
    a raise, which ``run_write`` would turn into « ENREGISTRÉE — NE PAS
    RÉESSAYER » for a dossier that stands, nor a refusal, whose retry would
    refuse the file number as taken. The engine notes its writes IDEMPOTENT
    (``provenance.note_commit(…, idempotent=True)``): a failure of this call
    after the tree still names only the dossier, and the button (or the
    first document filed there) completes what a failure left out.
    """
    try:
        _report, errors = folder_model.ensure_default_tree(dossier_id)
    except Exception:
        log_unexpected("mcp default folder tree failed",
                       dossier_id=loggable_id(dossier_id))
        return [_DEFAULT_TREE_FAILED]
    return [_DEFAULT_TREE_FAILED] if errors else []


_OUVERTURE_PROTOCOL_FAILED = (
    "Le protocole d'ouverture du dossier n'a pas pu être initialisé : le "
    "dossier, lui, est bien créé — ne le recréez pas. Vous pouvez créer "
    "ou compléter les vérifications d'ouverture dans l'onglet Protocole du "
    "dossier."
)


def _ouverture_protocol_warnings(dossier: dict) -> list[str]:
    """Auto-seed the ``ouverture`` track protocol right after ``create_dossier``
    commits. Skips closed/archived dossiers and notes its write idempotent so
    post-commit replay reporting stays focused on the dossier row itself.
    """
    dossier_id = (dossier or {}).get("id") or ""
    if not dossier_id or dossier.get("status") in _CLOSED_STATUSES:
        return []
    try:
        _proto, errors = protocol_model.ensure_ouverture_protocol(
            dossier_id, dossier=dossier
        )
    except Exception:
        log_unexpected(
            "mcp ouverture protocol init failed",
            dossier_id=loggable_id(dossier_id),
        )
        return [_OUVERTURE_PROTOCOL_FAILED]
    return [_OUVERTURE_PROTOCOL_FAILED] if errors else []


def _prescription_warnings(doc: dict, supplied: dict) -> list[str]:
    """Say when the « date pour agir » was COMPUTED rather than imported.

    ``_apply_prescription_deadline`` overwrites ``prescription_date`` as soon
    as ``droit_action_date`` and a periodic ``prescription_type`` coexist —
    silently, and the connector cannot force a historical value past it.
    """
    if not (supplied.get("droit_action_date") and supplied.get("prescription_type")):
        return []
    if not doc.get("prescription_date"):
        return []
    return [
        "La « date pour agir » a été CALCULÉE à partir du droit d'action et "
        f"du délai confirmé : {date_str(_as_utc(doc.get('prescription_date')))}. "
        "Elle n'est pas reprise telle quelle de l'ancien système — vérifiez-la."
    ]


# ── 40. update_dossier (WRITE — remplace la valeur nommée) ──────────────


def update_dossier(args: dict) -> dict:
    return run_write(
        "update_dossier", args, lambda: _update_dossier_impl(args)
    )


def _update_dossier_impl(args: dict) -> dict:
    dossier_id = (args.get("dossier_id") or "").strip()
    if not dossier_id:
        raise ToolArgumentError("`dossier_id` est requis.")

    # Tripwire. `status` is not declared, so additionalProperties: false
    # already rejects it — this carries the REASON, so a future schema slip
    # becomes a French refusal instead of a silent DavX5 desync: the model
    # never runs the drain (services/dossier_dav does), so a status written
    # here would leave the dossier's tasks, notes and hearings on the phone.
    if "status" in args:
        raise ToolArgumentError(
            "Le statut d'un dossier ne se change pas par update_dossier : "
            "utilisez set_dossier_status, qui vide ou rétablit sa collection "
            "DavX5 comme l'application. Un statut écrit ici laisserait ses "
            "tâches, ses notes et ses audiences sur le téléphone."
        )

    # STRICT (fixes of lot 4): an outage is never « Dossier introuvable ».
    existing = _read_dossier_strict(dossier_id)
    # A trust entry regenerates the dossier's etag too, so a movement of the
    # client's funds since the caller's read also refuses the edit: the
    # refusal is right (the stored record changed), and re-reading is the
    # whole remedy.
    expected = _expected_etag(
        args, existing, tool="update_dossier",
        subject="Ce dossier a été modifié",
    )

    data = _dossier_field_updates(args, allow_clear=True)
    for key in ("title", "sommaire", "forum_type", "forum",
                "district_judiciaire", "legacy_ref"):
        if key in args:
            data[key] = _clean_entity_text(
                str(args[key] or ""), key,
                _SOMMAIRE_MAX if key == "sommaire" else None,
            )
    if "opened_date" in args:
        when = _write_date(args, "opened_date", required=False)
        if when is not None:
            data["opened_date"] = when

    # Party arrays are APPEND-only. _rebuild_party_mirrors recomputes
    # client_ids from whatever it is handed, with no diff and no warning:
    # passing [A] to a dossier holding [A, B] would DELETE B in silence and
    # report a success.
    for arg_key, field in (
        ("add_clients", "clients"),
        ("add_opposing_parties", "opposing_parties"),
    ):
        additions = _resolve_party_entries(args.get(arg_key), arg_key)
        if not additions:
            continue
        current = list(existing.get(field) or [])
        present = {c.get("id") for c in current}
        already = [a["id"] for a in additions if a["id"] in present]
        if already:
            raise ToolArgumentError(
                f"Ces parties figurent déjà dans `{field}` : "
                + ", ".join(sorted(already))
                + ". Rien n'a été écrit."
            )
        data[field] = current + additions

    if not data:
        raise ToolArgumentError(
            "Aucun champ à corriger : fournissez au moins un champ."
        )
    if "legacy_ref" in data and data["legacy_ref"] != existing.get("legacy_ref", ""):
        _refuse_legacy_ref_collision("dossiers", data["legacy_ref"])

    merged_forum = {
        **{k: existing.get(k, "") for k in
           ("forum_type", "forum", "district_judiciaire", "court_file_number",
            "tribunal", "competence", "palais_de_justice", "greffe_number",
            "juridiction_number")},
        **{k: v for k, v in data.items() if k in (
            "forum_type", "forum", "district_judiciaire", "court_file_number")},
    }
    if "court_file_number" in data and (
        merged_forum.get("forum_type", "judiciaire") == "judiciaire"
    ):
        merged_forum.update(_derive_court_metadata(data["court_file_number"]))
    touches_forum = any(
        k in data for k in
        ("forum_type", "forum", "district_judiciaire", "court_file_number")
    )
    warnings: list[str] = []
    if touches_forum:
        before = dict(merged_forum)
        dossier_model.normalize_forum(merged_forum)
        warnings = _forum_warnings(before, merged_forum)
        data.update(merged_forum)


    dossier, errors = dossier_model.update_dossier(
        dossier_id, data, expected_etag=expected
    )
    _raise_if_stale(
        errors, tool="update_dossier", subject="Ce dossier a été modifié",
        reread=lambda: dossier_model.get_dossier(dossier_id),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))
    warnings.extend(_prescription_warnings(dossier, data))
    return _dossier_write_result(
        dossier, verb="updated", warnings=warnings
    )


# ══════════════════════════════════════════════════════════════════════
# Lot 4b — DOSSIERS: the status (DavX5 drain / restore) and the party links
# ══════════════════════════════════════════════════════════════════════
#
# Both tools write the dossier through the MODEL's rules — the drain service
# (services/dossier_dav, the web route's own door) and the one-entry link
# helpers of models/dossier (lot 4a), whose guards meet the web form's. The
# handlers resolve, repeat the guards a caller can trip as named French
# refusals, and REPORT: a dossier is not a DAV collection, but its status
# decides whether its collection is on the phone, which is why
# set_dossier_status reports its own `dav` block (and never the
# ctag_bumped/dav_synced pair of a DAV-exposed record).

_DOSSIER_SUBJECT = "Ce dossier a été modifié"
_DOSSIER_NOT_FOUND = (
    "Dossier introuvable : {id}. Utilisez list_dossiers ou get_dossier pour "
    "obtenir un dossier_id valide."
)
# The ONE refusal of a dossier read that failed (fixes of lot 4), for every
# write that resolves a dossier — logged under ``read_unavailable``, never
# the « argument_refused » of a caller mistake: nothing is wrong with the
# call, and the same call will run once the store answers.
_DOSSIER_UNREADABLE = "Le dossier n'a pas pu être lu — réessayez."
_CLOSED_STATUSES = ("fermé", "archivé")
# How to retry a result marked _no_replay (fixes of lot 4) — TRUE in every
# case, not only the usual one. Such a result is never stored and its claim
# is released, so the same key normally re-runs the call; but a release
# that failed on a store blip leaves the claim PENDING, and the same-key
# retry is then refused « encore en cours » for the in-flight window and
# « interrompu » after it (mcp/write_support._refuse_pending) — a promise
# that « the same key is fine » would strand the caller there. Both tools
# are safe to re-run under a NEW key after a re-read: asking for the status
# the dossier has only re-applies its visibility, and a name already
# refreshed reads « inchangé ». {reread} completes « relisez … ».
_NO_REPLAY_RETRY = (
    "Un résultat incomplet n'est jamais conservé : la même idempotency_key "
    "relance donc normalement l'appel. Si cette reprise est refusée comme "
    "« encore en cours », attendez, puis réessayez avec la MÊME clé ; si "
    "elle est refusée comme « interrompu », relisez {reread} avec une "
    "NOUVELLE clé."
)
# set_dossier_status takes no expected_etag (it compare-and-sets against its
# own read), so its stale refusal names the reads that show the dossier.
_DOSSIER_READERS = ("get_dossier", "list_dossiers")


def _read_for_write(reader: Callable[[str], Optional[dict]], record_id: str,
                    *, unreadable: str) -> Optional[dict]:
    """The record a write names, read STRICTLY (finitions, sync-6 /
    robustness-3): ``None`` only when the store SAID it is absent; a read
    that FAILED refuses *unreadable* under reason ``read_unavailable``, after
    an ERROR line carrying the traceback.

    The fail-open getters these writes used swallowed a blip into ``None``
    and answered « … introuvable » — with the instruction to go look for
    another id (« Utilisez list_notes », « Créez-le avec create_partie ») —
    about a record that EXISTS: the path to a duplicate note, task or
    contact (which a contact write bumps into the phone's address book).
    Logged under ``argument_refused``, the outage was also invisible to the
    stop-the-batch signal. *reader* is a model's ``*_strict`` getter.

    An id that cannot name ONE record (``document.is_addressable_id``: empty,
    a « / », « . », « .. », a reserved ``__x__``) is an ABSENCE and is never
    read (review of the finitions — the rule of ``_read_dossier_strict``):
    the store refuses such a read, and « réessayez » under
    ``read_unavailable`` — the stop-the-batch signal — would send the caller
    retrying a call that can never succeed; and a slashed id is re-split by
    the client into a path that reads a record DEEPER in the tree (a note's
    revision, read as the note)."""
    if not document_model.is_addressable_id(record_id):
        return None
    try:
        return reader(record_id)
    except Exception:
        log_unexpected("mcp write: record unreadable")
        raise ToolArgumentError(unreadable, reason="read_unavailable")


def _read_dossier_strict(dossier_id: str, *, advice: str = "") -> dict:
    """The dossier, read STRICTLY — an outage is never « introuvable ».

    « Dossier introuvable » (+ *advice*) only when the store SAID so; a
    read that failed refuses :data:`_DOSSIER_UNREADABLE` (reason
    ``read_unavailable``), after an ERROR line carrying the traceback. One
    exception: an id the store itself refuses (« . », « .. », a reserved
    ``__x__``, a character a path segment cannot carry) can hold no dossier
    — dossier ids are server-minted UUIDv4 — so its failed read is
    « introuvable »: « réessayez » would send the caller retrying a call
    that can never succeed (the DAV PUT path's rule for resource names,
    ``models.dav_ids.valid_resource_id``)."""
    try:
        dossier = dossier_model.get_dossier_strict(dossier_id)
    except Exception:
        if dav_ids.valid_resource_id(dossier_id):
            log_unexpected("mcp dossier write: dossier unreadable")
            raise ToolArgumentError(
                _DOSSIER_UNREADABLE, reason="read_unavailable")
        dossier = None
    if dossier is None:
        raise ToolArgumentError(
            _DOSSIER_NOT_FOUND.format(id=dossier_id) + advice)
    return dossier


def _prescription_moved_warning(before: dict, after: Optional[dict]) -> list[str]:
    """Every dossier save re-derives the « date pour agir » from the recourse
    fields (models/dossier._apply_prescription_deadline): even a status or a
    link edit can MOVE it. Said, never left silent."""
    if after is None:
        return []
    old = date_str(_as_utc(before.get("prescription_date")))
    new = date_str(_as_utc(after.get("prescription_date")))
    if old == new:
        return []
    return [
        "La « date pour agir » du dossier a été recalculée à "
        f"l'enregistrement : {old or 'aucune'} → {new or 'aucune'}. "
        "Vérifiez-la."
    ]


def _dav_block(dav: Any) -> dict:
    return {
        "direction": dav.direction,
        "resources": int(dav.resources),
        "ctag_bumped": bool(dav.ctag_bumped),
        "complete": bool(dav.complete),
    }


def _closing_warnings(dossier_id: str, doc: dict, dav: Any) -> list[str]:
    """What closing (fermé / archivé, from an active status) changes beyond
    the status itself — each read FAIL-OPEN: the status is committed, and a
    warning that cannot be computed is omitted, never guessed."""
    warnings: list[str] = []
    if dav.resources:
        warnings.append(
            f"Ses {dav.resources} tâche(s), note(s) et audience(s) quittent le "
            "téléphone (DavX5) ; elles restent dans l'application — et les "
            "tâches et audiences, à son agenda."
        )
    derived = dossier_model.derive_prescription(doc)
    if doc.get("prescription_date") and derived["status"] not in (
            "interrompue", "imprescriptible"):
        # The date the alerts ANNOUNCE is the EFFECTIVE one (a reconnaissance
        # or a suspension moves it later — derive_prescription, the seam the
        # alerts read), not the raw prescription_date.
        cited = derived.get("date_effective") or doc.get("prescription_date")
        warnings.append(
            "Le dossier sort des alertes de prescription (get_agenda, "
            "tableau de bord) : sa date pour agir du "
            f"{date_str(_as_utc(cited))} ne sera plus annoncée."
        )
    if int(doc.get("trust_balance") or 0):
        warnings.append(
            "Le dossier détient encore "
            f"{format_cents(int(doc.get('trust_balance') or 0))} en "
            "fidéicommis : ces sommes restent au registre."
        )
    try:
        protocol = protocol_model.get_protocol_for_dossier(dossier_id)
    except Exception:
        protocol = None
    if protocol and protocol.get("status") == "actif":
        warnings.append(
            "Son protocole reste « actif » : ses étapes continuent de paraître "
            "à l'agenda (get_agenda). Suspendez-le ou complétez-le "
            "(update_protocol) si c'est voulu."
        )
    try:
        unbilled = (len(time_entry_model.get_unbilled_time_entries(dossier_id))
                    + len(expense_model.get_unbilled_expenses(dossier_id)))
    except Exception:
        unbilled = 0
    if unbilled:
        warnings.append(
            f"{unbilled} entrée(s) de temps ou déboursé(s) non facturé(s) "
            "restent au dossier."
        )
    return warnings


def set_dossier_status(args: dict) -> dict:
    return run_write(
        "set_dossier_status", args, lambda: _set_dossier_status_impl(args)
    )


def _set_dossier_status_impl(args: dict) -> dict:
    dossier_id = str(args.get("dossier_id") or "").strip()
    if not dossier_id:
        raise ToolArgumentError("`dossier_id` est requis.")
    status = str(args.get("status") or "")
    if status not in dossier_model.VALID_STATUSES:
        raise ToolArgumentError(
            "`status` : actif, en_attente, fermé ou archivé."
        )
    existing = _read_dossier_strict(dossier_id)
    old_status = str(existing.get("status") or "")

    closed_arg = str(args.get("closed_date") or "").strip()
    closed: Optional[datetime] = None
    if closed_arg:
        if status not in _CLOSED_STATUSES:
            raise ToolArgumentError(
                "`closed_date` n'accompagne que le statut « fermé » ou "
                "« archivé » : un dossier ouvert n'a pas de date de "
                "fermeture."
            )
        closed = _write_date(args, "closed_date", required=False)
        if closed.date() > deadlines.today_mtl():
            raise ToolArgumentError(
                "`closed_date` est dans le futur : un dossier se ferme au "
                "plus tard aujourd'hui (Montréal)."
            )
        opened = _as_utc(existing.get("opened_date"))
        if isinstance(opened, datetime) and closed.date() < opened.date():
            raise ToolArgumentError(
                "`closed_date` précède la date d'ouverture du dossier "
                f"({date_str(opened)})."
            )

    data: dict[str, Any] = {}
    if status != old_status:
        data["status"] = status
    if closed is not None and closed != _as_utc(existing.get("closed_date")):
        data["status"] = status
        data["closed_date"] = closed
    etag = concurrency.etag_of(existing)
    commit = (
        (lambda: dossier_model.update_dossier(
            dossier_id, data, expected_etag=etag))
        if data else None
    )
    transition = dossier_dav_service.run_status_transition(
        dossier_id, old_status, status, commit, reconcile_always=True,
    )
    if transition.errors:
        _raise_if_stale(
            transition.errors, tool="set_dossier_status",
            subject=_DOSSIER_SUBJECT,
            reread=lambda: dossier_model.get_dossier(dossier_id),
            readers=_DOSSIER_READERS,
        )
        if transition.errors == [dossier_dav_service.MEMBERS_UNREADABLE_ERROR]:
            raise ToolArgumentError(
                "Les tâches, les notes et les audiences du dossier n'ont pas "
                "pu être lues : le fermer ou le rouvrir maintenant laisserait "
                "le téléphone faux. Rien n'a été modifié — réessayez dans un "
                "instant."
            )
        raise ToolArgumentError("; ".join(transition.errors))

    # ── Committed (or nothing to write): nothing below may refuse. ─────
    doc = transition.doc if transition.doc is not None else existing
    dav = transition.dav
    written_status = str(doc.get("status") or status)
    # The status the phone ENDED on. After its DAV write the service re-reads
    # the stored status and, when another writer (the application, another
    # call) changed it meanwhile, applies THAT status's visibility instead
    # (services/dossier_dav._settle). Reporting the status this call wrote —
    # and « its tasks leave the phone » — would then contradict both the
    # store and the phone (review of lot 4b step 3).
    now_status = str(dav.status or written_status)
    moved = now_status != written_status
    moving = dav.error == dossier_dav_service.ERR_STATUS_MOVING
    warnings: list[str] = []
    if not data:
        warnings.append(
            f"Le dossier est déjà « {written_status} » : rien n'a été écrit ; "
            "sa visibilité sur le téléphone a été réappliquée (une "
            "resynchronisation)."
        )
    if moved or moving:
        warnings.append(
            "Le statut du dossier a de nouveau changé pendant l'appel — dans "
            "l'application ou par un autre appel — : il est maintenant « "
            f"{now_status} », et le téléphone suit ce statut-là. Relisez le "
            "dossier (get_dossier) avant toute nouvelle demande."
        )
    was_active = dossier_dav_service.is_active(old_status)
    is_active = dossier_dav_service.is_active(now_status)
    try:
        # The transition's own consequences — only while it is still the
        # one in force; otherwise the warning above says what happened.
        if moved or moving:
            pass
        elif data and was_active and not is_active:
            warnings.extend(_closing_warnings(dossier_id, doc, dav))
        elif data and not was_active and is_active:
            before = date_str(_as_utc(existing.get("closed_date")))
            if before:
                warnings.append(
                    f"Sa date de fermeture ({before}) est effacée, et sa "
                    "rétention avec elle."
                )
            warnings.append(
                "Sur le téléphone, DavX5 doit actualiser sa liste des "
                "collections — recochez le dossier s'il avait été décoché."
            )
        if (data and not (moved or moving) and now_status == "en_attente"
                and old_status == "actif"):
            warnings.append(
                "« en_attente » : le dossier reste sur le téléphone et dans "
                "les alertes de prescription, mais sort des vues filtrées sur "
                "« actif » — le rapport de couverture par défaut notamment."
            )
        warnings.extend(_prescription_moved_warning(existing, transition.doc))
    except Exception:
        log_unexpected("mcp set_dossier_status: warnings failed")
    if not dav.complete and (moved or moving):
        # « Call again with the SAME status » would overwrite the other
        # writer's newer status: the repair here starts with a re-read, and
        # is ANOTHER call (other arguments) — hence a new key, which always
        # runs, where the same key with other arguments could be refused as
        # a conflict while this call's claim is still held.
        warnings.append(
            "La mise à jour du téléphone (DavX5) est INCOMPLÈTE. Relisez "
            "d'abord le dossier (get_dossier), puis rappelez "
            "set_dossier_status avec le statut RELU — jamais celui de cet "
            "appel sans l'accord du juriste — et une NOUVELLE "
            "idempotency_key (c'est un autre appel) : l'appel réapplique la "
            "visibilité sans rien changer."
        )
    elif not dav.complete:
        warnings.append(
            "Le statut est enregistré, mais la mise à jour du téléphone "
            "(DavX5) est INCOMPLÈTE. Renvoyez le MÊME appel (même statut) : "
            "il la refait. " + _NO_REPLAY_RETRY.format(
                reread="le dossier (get_dossier), puis demandez le statut "
                       "relu")
        )

    payload = _dossier_write_result(doc, verb="updated", warnings=warnings)
    payload.update({
        "outcome": "applied" if data else "unchanged",
        "status_before": old_status,
        "status_after": now_status,
        "closed_date": date_str(_as_utc(doc.get("closed_date"))),
        "closed_date_before": date_str(_as_utc(existing.get("closed_date"))),
        "dav": _dav_block(dav),
    })
    if not dav.complete:
        payload[NO_REPLAY_KEY] = True
    return payload


# ── update_dossier_party (WRITE — LINKS) ─────────────────────────────────

_PARTY_ACTIONS = ("update", "remove", "refresh_names")
# The arguments each action accepts — anything else a caller sends is
# refused by name, never ignored (a `roles` on a remove would otherwise be
# silently dropped while the caller believed it applied).
_PARTY_ACTION_ARGS = {
    "update": ("dossier_id", "partie_id", "side", "roles", "avocat_partie_id",
               "expected_etag"),
    "remove": ("dossier_id", "partie_id", "side", "expected_etag"),
    "refresh_names": ("dossier_id", "partie_id"),
}
_PARTY_ARGS = ("dossier_id", "partie_id", "side", "roles", "avocat_partie_id",
               "expected_etag")


def update_dossier_party(args: dict) -> dict:
    return run_write(
        "update_dossier_party", args, lambda: _update_dossier_party_impl(args)
    )


def _update_dossier_party_impl(args: dict) -> dict:
    action = args.get("action")
    if action not in _PARTY_ACTIONS:
        raise ToolArgumentError("`action` : update, remove ou refresh_names.")
    stray = [k for k in _PARTY_ARGS
             if k in args and k not in _PARTY_ACTION_ARGS[action]]
    if stray:
        raise ToolArgumentError(
            f"`action` « {action} » n'accepte pas "
            + ", ".join(f"`{k}`" for k in stray) + "."
        )
    if action == "refresh_names":
        return _refresh_dossier_party_names(args)

    dossier_id = str(args.get("dossier_id") or "").strip()
    partie_id = str(args.get("partie_id") or "").strip()
    if not dossier_id or not partie_id:
        raise ToolArgumentError(
            f"`action` « {action} » exige `dossier_id` et `partie_id`."
        )
    if (action == "update" and "roles" not in args
            and "avocat_partie_id" not in args):
        raise ToolArgumentError(
            "Rien à modifier : donnez `roles` et/ou `avocat_partie_id`."
        )
    # STRICT, like set_dossier_status: the fail-open get_dossier would read
    # an outage as « Dossier introuvable » and send the caller hunting for a
    # dossier that exists (review of lot 4b step 3).
    existing = _read_dossier_strict(dossier_id)
    expected = _expected_etag(
        args, existing, tool="update_dossier_party", subject=_DOSSIER_SUBJECT,
    )
    side = args.get("side")

    if action == "update":
        # The argument is `avocat_partie_id` — the name create_dossier's
        # and update_dossier's party entries use (fixes of lot 4: it was
        # `avocat_id`, the STORED field's name, so one lawyer went by two
        # names across the connector); the model keyword and the result's
        # avocat_id_before / _after keep the stored name.
        avocat_id = args.get("avocat_partie_id")
        if avocat_id is not None:
            avocat_id = str(avocat_id).strip()
            # Named here, where the model would only say « Avocat
            # introuvable » without the way to find a valid id.
            if avocat_id and not _other_partie_exists(avocat_id):
                raise ToolArgumentError(
                    f"Avocat introuvable : {avocat_id}. Utilisez list_parties "
                    "pour obtenir l'id d'un contact existant."
                )
        doc, errors, report = dossier_model.update_dossier_party(
            dossier_id, partie_id, side=side,
            roles=args.get("roles") if "roles" in args else None,
            avocat_id=avocat_id, expected_etag=expected,
        )
    else:
        doc, errors, report = dossier_model.remove_dossier_party(
            dossier_id, partie_id, side=side, expected_etag=expected,
        )
    _raise_if_stale(
        errors, tool="update_dossier_party", subject=_DOSSIER_SUBJECT,
        reread=lambda: dossier_model.get_dossier(dossier_id),
    )
    if errors:
        message = "; ".join(errors)
        if errors == [dossier_model.PARTY_NOT_ON_DOSSIER]:
            message += (
                " Pour l'y ajouter : update_dossier, avec add_clients ou "
                "add_opposing_parties."
            )
        raise ToolArgumentError(message)

    # ── Committed (or nothing to write): nothing below may refuse. ─────
    changed = bool(report.get("changed"))
    warnings: list[str] = []
    try:
        warnings.extend(_party_link_warnings(
            action, existing, doc, report, partie_id))
    except Exception:
        log_unexpected("mcp update_dossier_party: warnings failed")
    payload = _dossier_write_result(doc, verb="updated", warnings=warnings)
    party: dict[str, Any] = {
        "partie_id": partie_id,
        "side": str(report.get("side") or ""),
        "name": str(report.get("name") or ""),
    }
    if action == "update":
        party.update({
            "roles_before": list(report.get("roles_before") or []),
            "roles_after": list(report.get("roles_after") or []),
            "avocat_id_before": str(report.get("avocat_id_before") or ""),
            "avocat_id_after": str(report.get("avocat_id_after") or ""),
            "avocat_name_after": str(report.get("avocat_name_after") or ""),
        })
    else:
        party.update({
            "was_first_client": bool(report.get("was_first_client")),
            "journaled": bool(report.get("journaled")),
        })
    payload.update({
        "action": action,
        "outcome": "applied" if changed else "unchanged",
        "party": party,
        "role_before": str(report.get("role_before") or ""),
        "role_after": str(report.get("role_after") or ""),
    })
    return payload


def _party_link_warnings(
    action: str, before: dict, after: dict, report: dict, partie_id: str,
) -> list[str]:
    """What a link write changed beyond the entry — computed after the
    commit, each read fail-open (the caller wraps the whole)."""
    if not report.get("changed"):
        return ["Cette partie est déjà ainsi au dossier : rien n'a été écrit."]
    warnings: list[str] = []
    role_before = str(report.get("role_before") or "")
    role_after = str(report.get("role_after") or "")
    if role_before != role_after:
        warnings.append(
            "Le rôle dérivé du dossier (cité par les gabarits : "
            "{{dossier.role}}, les intitulés) passe de "
            f"« {role_before or 'aucun'} » à « {role_after or 'aucun'} »."
        )
    if action == "update":
        live = partie_model.get_partie(partie_id)
        if live is not None and partie_model.display_name(live).strip() != str(
                report.get("name") or "").strip():
            warnings.append(
                "Le nom enregistré au dossier pour cette partie diffère de sa "
                "fiche actuelle : rafraîchissez-le (action refresh_names) si "
                "les procédures doivent citer le nom actuel."
            )
    else:
        warnings.append(
            "Le LIEN est retiré ; le contact lui-même reste, inchangé. "
            + ("Le retrait est inscrit au journal des suppressions "
               "(list_deletions, dossier_party)."
               if report.get("journaled") else
               "Le retrait n'a pas pu être inscrit au journal des "
               "suppressions.")
        )
        if report.get("was_first_client"):
            warnings.append(
                "C'était le PREMIER client : les prochaines factures de ce "
                "dossier s'adresseront par défaut au nouveau premier client ; "
                "les factures déjà émises gardent leur destinataire."
            )
    warnings.extend(_prescription_moved_warning(before, after))
    return warnings


def _refresh_dossier_party_names(args: dict) -> dict:
    dossier_id = str(args.get("dossier_id") or "").strip()
    partie_id = str(args.get("partie_id") or "").strip()
    if bool(dossier_id) == bool(partie_id):
        raise ToolArgumentError(
            "`action` « refresh_names » : donnez `dossier_id` (un dossier) OU "
            "`partie_id` (tous les dossiers de ce contact) — exactement un "
            "des deux."
        )
    # Resolved first, STRICTLY and by name: the model's own reads fail open,
    # so an outage would come back « introuvable » without the way to find a
    # valid id.
    if dossier_id:
        _read_dossier_strict(dossier_id)
    else:
        _read_partie_for_write(partie_id)
    rows, errors = dossier_model.refresh_party_names(
        dossier_id=dossier_id or None, partie_id=partie_id or None,
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))

    # ── Committed per row (or refused per row): nothing below may refuse.
    applied = sum(1 for r in rows if r["outcome"] == "applied")
    refused = sum(1 for r in rows if r["outcome"] == "refused")
    unchanged = len(rows) - applied - refused
    out_rows = [{
        "dossier_id": r["dossier_id"],
        "file_number": r["file_number"],
        "outcome": r["outcome"],
        "reason": r["reason"] or None,
        "etag": str(r.get("dossier_etag") or ""),
        "changes": [dict(c) for c in r["changes"]],
        "missing_partie_ids": list(r["missing_partie_ids"]),
        "prescription_date_moved": bool(r.get("prescription_date_moved")),
    } for r in rows]
    warnings: list[str] = []
    if applied:
        warnings.append(
            "Seuls les dossiers sont réécrits : les factures, les écritures "
            "au fidéicommis et les documents déjà produits gardent le nom "
            "qu'ils portaient."
        )
    if any(r["prescription_date_moved"] for r in out_rows):
        warnings.append(
            "La « date pour agir » d'au moins un dossier a été recalculée à "
            "l'enregistrement (prescription_date_moved) : vérifiez-la."
        )
    if any(r["missing_partie_ids"] for r in out_rows):
        warnings.append(
            "Des contacts cités n'existent plus : leur nom enregistré est "
            "conservé tel quel (missing_partie_ids)."
        )
    if refused:
        warnings.append(
            f"{refused} dossier(s) refusé(s) (voir reason) — les autres ont "
            "été traités. Renvoyez le MÊME appel pour réessayer les refusés "
            "(un dossier déjà rafraîchi se relit « inchangé »). "
            + _NO_REPLAY_RETRY.format(
                reread="les dossiers refusés (get_dossier), puis renvoyez "
                       "l'appel")
        )
    if not rows:
        warnings.append(
            "Ce contact n'est cité dans aucun dossier : rien n'a été écrit."
        )
    elif not applied and not refused:
        warnings.append("Tous les noms étaient à jour : rien n'a été écrit.")
    payload: dict[str, Any] = {
        "updated": True,
        "action": "refresh_names",
        "outcome": ("partial" if refused
                    else "applied" if applied else "unchanged"),
        "entity_type": "dossier",
        "dossiers": out_rows,
        "applied": applied,
        "unchanged": unchanged,
        "refused": refused,
        "warnings": warnings,
    }
    if dossier_id:
        # The one dossier's entity (its etag AS STORED now) — best-effort:
        # get_dossier fails open, and the rows carry each etag anyway.
        stored = dossier_model.get_dossier(dossier_id)
        if stored is not None:
            payload["entity"] = _dossier_entity(stored)
    try:
        log_dossier_event(
            "dossier_party_names_refreshed", dossier_id,
            via="mcp", by_contact=bool(partie_id), dossiers=len(rows),
            applied=applied, unchanged=unchanged, refused=refused,
        )
    except Exception:
        log_unexpected("mcp refresh_names logging failed")
    if refused:
        payload[NO_REPLAY_KEY] = True
    return payload


# ── 23. create_task (WRITE) ─────────────────────────────────────────────

def create_task(args: dict) -> dict:
    return run_write("create_task", args, lambda: _create_task_impl(args))


def _create_task_impl(args: dict) -> dict:
    # Tasks store None for « no dossier » (notes/hearings store "") —
    # collection_for handles all three, but the stored value must match
    # the model's convention.
    dossier_id, dossier = _resolve_write_dossier(args, required=False)
    title = _clean_entity_text(args.get("title") or "", "title")
    description = (args.get("description") or "").strip()
    stamp = f"*Créée par Claude le {format_date_fr(_today_mtl())}*"
    description = f"{description}\n\n{stamp}" if description else stamp
    description = _clean_entity_text(description, "description")
    due = _write_date(args, "due_date", required=False)
    phase, sous_phase = _resolve_phase_pair(args)

    # EXPLICIT whitelist. `status` is PINNED to « à_faire »: a caller-
    # supplied « terminée » would mint a completed task with a fabricated
    # completion timestamp (models/task auto-stamps completed_date) — and
    # create-only means creating WORK, never history.
    data = {
        "dossier_id": dossier_id or None,
        "dossier_file_number": dossier.get("file_number", ""),
        "dossier_title": dossier.get("title", ""),
        "title": title,
        "description": description,
        "priority": args.get("priority") or "normale",
        "category": args.get("category") or "autre",
        "status": "à_faire",
        "due_date": due,
        "phase": phase,
        "sous_phase": sous_phase,
        "created_via": "mcp",
    }

    def _entity(doc: dict) -> dict:
        return {
            "id": doc.get("id", ""),
            "dossier_id": doc.get("dossier_id") or "",
            "dossier_file_number": doc.get("dossier_file_number", ""),
            "dossier_title": doc.get("dossier_title", ""),
            "label": doc.get("title", ""),
            "date": date_str(doc.get("due_date")),
            "status": doc.get("status", ""),
            "priority": doc.get("priority", ""),
            "category": doc.get("category", ""),
            "phase": doc.get("phase", ""),
            "sous_phase": doc.get("sous_phase", ""),
        }

    task, errors = task_model.create_task(data)
    _raise_if_outcome_uncertain(errors, reread="list_tasks")
    if errors:
        raise ToolArgumentError("; ".join(errors))
    return _entity_write_result(
        "task", _entity(task), dossier=dossier, dav_exposed=True,
    )


# ── 24. create_hearing (WRITE) ──────────────────────────────────────────

def create_hearing(args: dict) -> dict:
    return run_write(
        "create_hearing", args, lambda: _create_hearing_impl(args)
    )


def _parse_hhmm(raw: str, name: str) -> tuple[int, int]:
    try:
        parsed = datetime.strptime(raw.strip(), "%H:%M")
        return parsed.hour, parsed.minute
    except (ValueError, AttributeError):
        raise ToolArgumentError(f"`{name}` doit être une heure HH:MM.")


_DEFAULT_REMINDER = 1440
_HEARING_CREATE_STATUSES = ("à_confirmer", "confirmée")


def _clean_conference_uri(raw: Any) -> str:
    """The video link, refused (naming the field) unless http/https.

    ``conference_uri`` is rendered as an ``<a href>`` in the application:
    the model's whitelist (``is_safe_conference_uri``) is its only guard,
    and it is REPEATED here so the refusal names the field instead of
    arriving as the model's generic sentence."""
    uri = _clean_entity_text(str(raw or ""), "conference_uri")
    if not hearing_model.is_safe_conference_uri(uri):
        raise ToolArgumentError(
            "« conference_uri » doit être une adresse http:// ou https:// — "
            "tout autre schéma serait un lien dangereux dans l'application. "
            "Rien n'a été écrit."
        )
    return uri


def _hearing_modality_data(args: dict, *, defaults: bool) -> dict:
    """modalite / conference_uri / reminder_minutes, by PRESENCE.

    With *defaults* (a creation) the model's own defaults are written
    explicitly, so the result echoes what was stored rather than what the
    model would have filled in behind the handler's back."""
    data: dict[str, Any] = {}
    if "modalite" in args:
        _refuse_outside_vocabulary(
            args, "modalite", hearing_model.VALID_MODALITES)
        data["modalite"] = args["modalite"]
    elif defaults:
        data["modalite"] = "présentiel"
    if "conference_uri" in args:
        data["conference_uri"] = _clean_conference_uri(args["conference_uri"])
    elif defaults:
        data["conference_uri"] = ""
    if "reminder_minutes" in args:
        value = args["reminder_minutes"]
        if (isinstance(value, bool)
                or value not in hearing_model.VALID_REMINDER_MINUTES):
            raise ToolArgumentError(
                "« reminder_minutes » : valeur hors vocabulaire. Valeurs "
                "admises : "
                + ", ".join(str(v) for v in hearing_model.VALID_REMINDER_MINUTES)
                + ". Rien n'a été écrit."
            )
        data["reminder_minutes"] = int(value)
    elif defaults:
        data["reminder_minutes"] = _DEFAULT_REMINDER
    return data


def _modality_warnings(doc: dict, args: dict) -> list[str]:
    """A video link stored beside a modality that does not show it — said,
    since the model keeps the link (round-trip) and the caller would
    otherwise believe the phone and Outlook carry it."""
    if not ({"modalite", "conference_uri"} & args.keys()):
        return []
    if doc.get("conference_uri") and doc.get("modalite") != "visioconférence":
        return [
            "Le lien de visioconférence est enregistré, mais il n'est "
            "transmis au téléphone et à Outlook qu'en modalité "
            "« visioconférence »."
        ]
    return []


def _hearing_create_data(args: dict) -> tuple[dict, dict]:
    """The model payload of a creation, and the resolved dossier.

    SHARED by create_hearing and create_hearing_series — a series is N
    copies of this one prototype, so the two tools cannot build it two
    ways. An EXPLICIT whitelist: ``id``/``vevent_uid`` are never
    addressable (create_hearing honoured a caller-supplied id with a set()
    until lot 1a, which here would have overwritten an existing event; it
    discards them now — only the DAV create's ``dav_id`` keyword names a
    document — and this whitelist stays as the belt). ``status`` is only
    à_confirmer (the default) or confirmée, and ``confirmation`` stays ""
    (visible everywhere — this is not a Bookings import)."""
    dossier_id, dossier = _resolve_write_dossier(args, required=False)
    title = _clean_entity_text(args.get("title") or "", "title")
    if not title:
        raise ToolArgumentError("`title` est requis.")
    hearing_type = args.get("hearing_type") or "rencontre"
    if hearing_type not in hearing_model.VALID_HEARING_TYPES:
        raise ToolArgumentError(
            "« hearing_type » : valeur hors vocabulaire — voir l'énumération "
            "du schéma. Rien n'a été créé."
        )
    status = args.get("status") or "à_confirmer"
    if status not in _HEARING_CREATE_STATUSES:
        raise ToolArgumentError(
            "« status » : à la création, seulement « à_confirmer » ou "
            "« confirmée ». Un report, une annulation ou un événement déjà "
            "tenu se consignent ensuite avec update_hearing. Rien n'a été "
            "créé."
        )
    all_day = bool(args.get("all_day"))

    raw_date = (args.get("date") or "").strip()
    if not raw_date:
        raise ToolArgumentError("`date` est requise (AAAA-MM-JJ).")
    day = _parse_iso_date(raw_date, "date")
    if all_day or not args.get("start_time"):
        # All-day (or timeless) events live at midnight UTC — the
        # date-only convention of the calendar layer.
        start_dt = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        end_dt = None
        all_day = True
    else:
        h, m = _parse_hhmm(args["start_time"], "start_time")
        start_dt = datetime(
            day.year, day.month, day.day, h, m, tzinfo=MTL
        ).astimezone(timezone.utc)
        end_dt = None
        if args.get("end_time"):
            eh, em = _parse_hhmm(args["end_time"], "end_time")
            end_dt = datetime(
                day.year, day.month, day.day, eh, em, tzinfo=MTL
            ).astimezone(timezone.utc)

    notes_text = (args.get("notes") or "").strip()
    stamp = f"*Créée par Claude le {format_date_fr(_today_mtl())}*"
    notes_text = f"{notes_text}\n\n{stamp}" if notes_text else stamp
    notes_text = _clean_entity_text(notes_text, "notes")

    data = {
        "dossier_id": dossier_id,
        "dossier_file_number": dossier.get("file_number", ""),
        "dossier_title": dossier.get("title", ""),
        "title": title,
        "hearing_type": hearing_type,
        "start_datetime": start_dt,
        "end_datetime": end_dt,
        "all_day": all_day,
        "location": _clean_entity_text(args.get("location") or "", "location"),
        "court": _clean_entity_text(args.get("court") or "", "court"),
        "judge": _clean_entity_text(args.get("judge") or "", "judge"),
        "notes": notes_text,
        "status": status,
        **_hearing_modality_data(args, defaults=True),
        "created_via": "mcp",
    }
    return data, dossier


def _hearing_entity(doc: dict) -> dict:
    """The event AS STORED after a write — the shape every calendar write
    result shares (create_hearing, update_hearing). ``etag`` is the one the
    next edit presents."""
    all_day = bool(doc.get("all_day"))
    start = _as_utc(doc.get("start_datetime"))
    end = _as_utc(doc.get("end_datetime"))
    return {
        "id": doc.get("id", ""),
        "dossier_id": doc.get("dossier_id") or "",
        "dossier_file_number": doc.get("dossier_file_number", ""),
        "dossier_title": doc.get("dossier_title", ""),
        "label": doc.get("title", ""),
        "date": date_str(start) if all_day else iso_mtl(start),
        "end": date_str(end) if all_day else iso_mtl(end),
        "hearing_type": doc.get("hearing_type", ""),
        "forum": hearing_model.forum_of(doc.get("hearing_type", "")),
        "all_day": all_day,
        "status": str(doc.get("status") or ""),
        "modalite": str(doc.get("modalite") or "présentiel"),
        "conference_uri": str(doc.get("conference_uri") or ""),
        "reminder_minutes": _reminder_minutes(doc),
        "serie_id": str(doc.get("serie_id") or ""),
        "source": str(doc.get("source") or ""),
        "etag": concurrency.etag_of(doc),
    }


def _create_hearing_impl(args: dict) -> dict:
    data, dossier = _hearing_create_data(args)
    hearing, errors = hearing_model.create_hearing(data)
    _raise_if_outcome_uncertain(errors, reread="list_hearings")
    if errors:
        raise ToolArgumentError("; ".join(errors))
    payload = _entity_write_result(
        "hearing", _hearing_entity(hearing), dossier=dossier, dav_exposed=True,
    )
    payload["warnings"].extend(_modality_warnings(hearing, args))
    return payload


# ── create_hearing_series (WRITE, lot 1b L7) ───────────────────────────

def create_hearing_series(args: dict) -> dict:
    return run_write(
        "create_hearing_series", args,
        lambda: _create_hearing_series_impl(args),
    )


def _create_hearing_series_impl(args: dict) -> dict:
    """N linked occurrences in ONE atomic batch, through the model.

    The CTag bump rides INSIDE the model's batch (``bump_ctag_in_batch``):
    committing and then bumping would leave N events live in the
    application that DavX5 never re-syncs. So this handler never bumps —
    no ``_entity_write_result`` (which would bump a second time), and no
    ``list_series`` re-read after the commit (it propagates errors, and a
    raise there would report a committed series as a failure)."""
    data, dossier = _hearing_create_data(args)
    frequency = str(args.get("frequency") or "")
    if frequency not in recurrence.VALID_FREQUENCIES:
        raise ToolArgumentError(
            "« frequency » : valeur hors vocabulaire. Valeurs admises : "
            + ", ".join(recurrence.VALID_FREQUENCIES) + ". Rien n'a été créé."
        )
    has_count = args.get("count") is not None
    has_until = bool(str(args.get("until") or "").strip())
    if has_count == has_until:
        raise ToolArgumentError(
            "Indiquez EXACTEMENT une borne : `count` (1 à "
            f"{recurrence.MAX_SERIE_OCCURRENCES}) ou `until` (AAAA-MM-JJ) — "
            "une série doit se terminer, et d'une seule façon. Rien n'a été "
            "créé."
        )
    count: Optional[int] = None
    until: Optional[date] = None
    if has_count:
        count = args["count"]
        if (isinstance(count, bool) or not isinstance(count, int)
                or not 1 <= count <= recurrence.MAX_SERIE_OCCURRENCES):
            raise ToolArgumentError(
                "« count » doit être un entier de 1 à "
                f"{recurrence.MAX_SERIE_OCCURRENCES}. Rien n'a été créé."
            )
    else:
        until = _parse_iso_date(str(args["until"]), "until")

    occurrences, errors = hearing_model.create_hearing_series(
        data, frequency, count=count, until=until,
    )
    # Before « Rien n'a été créé » below: that sentence is FALSE here.
    _raise_if_outcome_uncertain(errors, reread="list_hearings")
    if errors:
        # The model's words (utils.recurrence.validate_rule — French, never
        # a truncation: a series past the ceiling is refused whole).
        raise ToolArgumentError("; ".join(errors) + " Rien n'a été créé.")

    first = occurrences[0]
    serie_id = str(first.get("serie_id") or "")
    status = dossier.get("status", "")
    dav_visible = status in ACTIVE_DOSSIER_STATUSES
    warnings: list[str] = []
    if not dav_visible:
        warnings.append(
            f"Le dossier est « {status} » : la série est enregistrée et "
            "visible dans l'application, mais les dossiers fermés ou "
            "archivés ne sont pas exposés à DavX5 — elle n'apparaîtra pas "
            "sur le téléphone."
        )
    first_day = hearing_model.occurrence_day(first)
    if first_day is not None and first_day < deadlines.today_mtl():
        warnings.append(
            "La première occurrence est déjà passée : la série commence "
            "dans le passé, comme demandé."
        )
    warnings.extend(_modality_warnings(first, args))
    log_hearing_series_event(
        "series_created", serie_id,
        occurrences=len(occurrences),
        dossier_id=first.get("dossier_id", "") or "",
        frequence=frequency,
        ctag_bumped=True,
        via="mcp",
    )

    all_day = bool(first.get("all_day"))

    def _when(value) -> Optional[str]:
        value = _as_utc(value)
        return date_str(value) if all_day else iso_mtl(value)

    return {
        "created": True,
        "entity_type": "hearing_series",
        "entity": {
            "id": serie_id,
            "dossier_id": first.get("dossier_id") or "",
            "dossier_file_number": first.get("dossier_file_number", ""),
            "dossier_title": first.get("dossier_title", ""),
            "label": first.get("title", ""),
            "date": _when(first.get("start_datetime")),
            "hearing_type": first.get("hearing_type", ""),
            "forum": hearing_model.forum_of(first.get("hearing_type", "")),
            "all_day": all_day,
            "status": str(first.get("status") or ""),
            "modalite": str(first.get("modalite") or "présentiel"),
        },
        "serie_id": serie_id,
        "frequency": frequency,
        "rule_label": recurrence.describe(first.get("serie_rule")),
        "occurrences_count": len(occurrences),
        "occurrences": [
            {
                "id": occ.get("id", ""),
                "start": _when(occ.get("start_datetime")),
                "end": _when(occ.get("end_datetime")),
                "etag": concurrency.etag_of(occ),
            }
            for occ in occurrences
        ],
        # The bump committed in the same batch as the occurrences.
        "ctag_bumped": True,
        "dav_synced": dav_visible,
        "warnings": warnings,
    }


# ── update_hearing (WRITE, lot 1b L7) ──────────────────────────────────

_HEARING_SUBJECT = "Cet événement a été modifié"
_RDV_SUBJECT = "Ce rendez-vous a été modifié"
_HEARING_EDIT_KEYS = (
    "title", "hearing_type", "date", "start_time", "end_time", "all_day",
    "location", "court", "judge", "modalite", "conference_uri",
    "reminder_minutes", "notes", "notes_append", "status",
    "detach_from_series", "dossier_id",
)
_HEARING_TEXT_KEYS = ("location", "court", "judge")
_HEARING_SLOT_KEYS = ("start_datetime", "end_datetime", "all_day")
# D10 (resolved by the lawyer 2026-09-27, reversing lot 1b's « editable
# with a warning ») — on a CONFIRMED Bookings rendez-vous the Outlook
# meeting the CLIENT holds is the reference, and nothing here writes back
# to it (the Outlook mirror never mirrors a Bookings source). So the
# connector changes only what that meeting does not carry: the dossier the
# consultation is filed under, and its notes. Anything else — its slot, its
# status, its wording, its modality — would make Athéna disagree with the
# client's invitation, and is refused, pointing to Outlook (the Bookings
# sync then flags the change in Réception, where it is applied). The web
# form is NOT restricted: the lawyer keeps his hand in the application.
_BOOKINGS_OPEN_ARGS = frozenset({"dossier_id", "notes", "notes_append"})
_HEARING_SLOT_ARGS = ("date", "start_time", "end_time", "all_day")
_HEARING_CANCELLED = (
    "L'événement est annulé : il sort de get_agenda, sa copie dans votre "
    "calendrier Outlook est retirée au prochain passage du miroir ("
    f"{cron_schedule.cadence_fr('outlook')}), "
    "et le téléphone le montre annulé."
)
# The other direction, said as loudly: a status that takes an event OUT of
# « annulée » undoes a cancellation, and the « jamais » list promises that
# never happens in silence (mcp/disclosure NEVERS « uncancel »).
_HEARING_UNCANCELLED = (
    "L'événement n'est plus annulé : il revient dans get_agenda, le "
    "téléphone ne le montre plus annulé, et sa copie Outlook est recréée "
    "au prochain cycle."
)
# A confirmed Bookings rendez-vous whose Outlook meeting has since been
# moved or cancelled (the sync records a divergence, never overwrites a
# confirmed event): notes or a dossier filed here would build on a slot that
# may no longer hold. Said, never blocked — Réception is where it is
# resolved. Since D10 the MOVER is not necessarily the client: the refusal
# below sends the lawyer to Outlook to reschedule, and the sync cannot tell
# his move from the client's — so the sentence names the meeting, never who
# moved it (« Le client a déplacé » would attribute his own reschedule to
# the client).
_BOOKINGS_DIVERGENCE_UNSEEN = (
    "La réunion Outlook de ce rendez-vous a été déplacée ou annulée (par le "
    "client, ou dans Outlook même), et l'écart n'a pas encore été traité : "
    "voyez la Réception (onglet « Rendez-vous »), d'où on l'applique à "
    "Athéna, avant de vous fier à cette version."
)


def _read_hearing(hearing_id: str) -> dict:
    """The event an edit is about — « introuvable » only when the store SAID
    so (the :func:`_read_task` rule: ``get_hearing`` answers ``None`` on a
    read error too)."""
    try:
        hearing = hearing_model.get_hearing_strict(hearing_id)
    except Exception:
        raise ToolArgumentError(
            "Lecture de l'événement impossible — réessayez. Rien n'a été "
            "modifié."
        )
    if not hearing:
        raise ToolArgumentError(
            f"Événement introuvable : {hearing_id}. Utilisez list_hearings "
            "ou get_agenda pour obtenir un hearing_id valide. Rien n'a été "
            "modifié."
        )
    return hearing


def _refuse_undecided_booking(hearing: dict) -> None:
    """A Bookings import still awaiting (or refused) is not an event of the
    calendar: the MCP reads never show one, and ``get_hearing`` — which
    does not filter — must not become a side door that edits it. The
    decision has its own tool."""
    confirmation = hearing.get("confirmation") or ""
    if confirmation == "refusée":
        raise ToolArgumentError(
            "Cette demande Bookings a été refusée : elle ne se modifie plus. "
            "Rien n'a été modifié."
        )
    if confirmation:
        raise ToolArgumentError(
            "Cet événement est une demande Bookings qui attend votre "
            "décision : il ne se modifie pas ici. Confirmez-la ou refusez-la "
            "avec decide_rendez_vous (liste : list_hearings, bookings "
            "« pending »). Rien n'a été modifié."
        )


def _is_confirmed_booking(hearing: dict) -> bool:
    """A Bookings or portal appointment already confirmed (D10 lock applies)."""
    return (
        hearing.get("source") in hearing_model.RDV_SOURCES
        and not (hearing.get("confirmation") or "")
    )


def _booking_locked_args(args: dict, changed: list[str]) -> list[str]:
    """The arguments of this call that would CHANGE a confirmed Bookings
    rendez-vous beyond its dossier and notes (D10), in schema order.

    Judged on what the call would actually change (``changed``, computed on
    the renormalized document), never on presence alone: a value already
    stored is no disagreement with Outlook. A slot the model renormalizes on
    its own (a legacy event missing its end) names no argument, so it is
    never blamed on the caller."""
    changed_set = set(changed)
    slot_changed = bool(changed_set & set(_HEARING_SLOT_KEYS))
    names = []
    for key in _HEARING_EDIT_KEYS:
        if key not in args or key in _BOOKINGS_OPEN_ARGS:
            continue
        if key in _HEARING_SLOT_ARGS:
            hit = slot_changed
        elif key == "detach_from_series":
            hit = "serie_id" in changed_set
        else:
            hit = key in changed_set
        if hit:
            names.append(key)
    return names


def _refuse_locked_booking_change(
    args: dict, changed: list[str], *, source: str = "bookings"
) -> None:
    """D10 — a confirmed Bookings or portal rendez-vous changes here only by
    its dossier and its notes. Refused BEFORE any write, naming the arguments."""
    names = _booking_locked_args(args, changed)
    if not names:
        return
    plural = len(names) > 1
    if source == "portail":
        raise ToolArgumentError(
            f"{', '.join(f'`{n}`' for n in names)} "
            f"{'refusés' if plural else 'refusé'} : ce rendez-vous vient du "
            "portail client (réunion Teams), et le connecteur n'en change que "
            "le dossier (dossier_id) et les notes (notes, notes_append). Pour "
            "le reporter ou l'annuler, utilisez l'application Web ou Outlook. "
            "Rien n'a été modifié."
        )
    raise ToolArgumentError(
        f"{', '.join(f'`{n}`' for n in names)} "
        f"{'refusés' if plural else 'refusé'} : ce rendez-vous vient de "
        "Bookings, et c'est la réunion Outlook que le client détient qui "
        "fait foi — le connecteur n'en change que le dossier (dossier_id) "
        "et les notes (notes, notes_append). Pour le reporter ou l'annuler, "
        "faites-le dans Outlook : le report ou l'annulation y est repéré par "
        "la prochaine synchronisation Bookings ("
        f"{cron_schedule.cadence_fr('bookings')}) et signalé dans la "
        "Réception (onglet « Rendez-vous »), d'où on l'applique à Athéna. "
        "Tout autre changement se fait dans l'application, dont le "
        "formulaire n'est pas restreint — la réunion Outlook, elle, ne suit "
        "pas. Rien n'a été modifié."
    )


def _hearing_slot_data(args: dict, existing: dict) -> dict:
    """The slot keys of an edit, from date / start_time / end_time /
    all_day — Montréal wall-clock in, UTC out.

    * An omitted day keeps the stored civil day (``occurrence_day``: the
      UTC date of an all-day event, the Montréal date of a timed one).
    * An omitted start hour keeps the stored MONTRÉAL wall-clock hour, and
      the instant is recomputed on the new day through ``mtl_to_utc`` — so
      « 9 h » stays 9 h across a daylight-saving change (the series rule,
      ``models.hearing._occurrence_slots``).
    * An omitted end is left to the model, which keeps the stored duration
      (``_renormalize_slot``) — or, on an all-day ↔ timed flip, the
      default slot.
    """
    if not any(k in args for k in ("date", "start_time", "end_time", "all_day")):
        return {}
    stored_all_day = bool(existing.get("all_day"))
    if "all_day" in args:
        all_day = bool(args["all_day"])
    elif "start_time" in args or "end_time" in args:
        all_day = False
    else:
        all_day = stored_all_day
    if all_day and ("start_time" in args or "end_time" in args):
        raise ToolArgumentError(
            "« all_day » vrai n'admet ni start_time ni end_time : un "
            "événement d'une journée entière n'a pas d'heure. Rien n'a été "
            "modifié."
        )
    toggled = all_day != stored_all_day
    if "date" in args:
        day = _parse_iso_date(str(args["date"]), "date")
    else:
        day = hearing_model.occurrence_day(existing)
    if day is None:
        raise ToolArgumentError(
            "`date` est requise : l'événement enregistré n'a pas de date "
            "lisible. Rien n'a été modifié."
        )
    data: dict[str, Any] = {}
    if "all_day" in args or toggled:
        data["all_day"] = all_day
    if all_day:
        if "date" in args or toggled:
            data["start_datetime"] = datetime(
                day.year, day.month, day.day, tzinfo=timezone.utc)
        return data

    if "start_time" in args:
        hh, mm = _parse_hhmm(str(args["start_time"]), "start_time")
        wall = dtime(hh, mm)
    elif stored_all_day:
        raise ToolArgumentError(
            "`start_time` est requis pour donner une heure à un événement "
            "d'une journée entière. Rien n'a été modifié."
        )
    else:
        stored_start = _as_utc(existing.get("start_datetime"))
        if not isinstance(stored_start, datetime):
            raise ToolArgumentError(
                "`start_time` est requis : l'événement enregistré n'a pas "
                "d'heure de début lisible. Rien n'a été modifié."
            )
        wall = stored_start.astimezone(MTL).time().replace(tzinfo=None)
    start = mtl_to_utc(datetime.combine(day, wall))
    if "date" in args or "start_time" in args or toggled:
        data["start_datetime"] = start
    if "end_time" in args:
        eh, em = _parse_hhmm(str(args["end_time"]), "end_time")
        end = mtl_to_utc(datetime.combine(day, dtime(eh, em)))
        if end <= start:
            raise ToolArgumentError(
                "« end_time » doit suivre l'heure de début, le même jour. "
                "Rien n'a été modifié."
            )
        data["end_datetime"] = end
    return data


def _appended_hearing_notes(existing: dict, raw: Any) -> str:
    """The notes AS THEY WILL BE STORED after an append — validated whole.

    The length is checked FIRST (``sanitize`` truncates at 2000 with no
    signal), then the post-condition ``sanitize(combined) == combined``:
    an unpaired ``<`` already in the notes plus a ``>`` in the addition
    would make the tag regex span the join and delete text — both halves
    pass a per-field check (the append_to_note lesson)."""
    addition = str(raw or "").strip()
    if not addition:
        raise ToolArgumentError(
            "« notes_append » est vide. Rien n'a été modifié.")
    stored = str(existing.get("notes") or "")
    stamp = f"*Ajouté par Claude le {format_date_fr(_today_mtl())}*"
    combined = (f"{stored}\n\n{stamp}\n{addition}" if stored.strip()
                else f"{stamp}\n{addition}")
    if len(combined) > _ENTITY_FIELD_MAX:
        raise ToolArgumentError(
            f"Les notes ainsi complétées dépasseraient {_ENTITY_FIELD_MAX} "
            f"caractères ({len(combined)}) — elles seraient tronquées à "
            "l'enregistrement. Raccourcissez l'ajout, ou versez le détail "
            "dans une note (create_note). Rien n'a été modifié."
        )
    if not _survives_storage(combined, _ENTITY_FIELD_MAX):
        raise ToolArgumentError(
            "Les notes ainsi complétées contiennent du texte entre chevrons "
            "qui serait supprimé à l'enregistrement (avec celui qu'elles "
            f"portent déjà). {_CHEVRON_ADVICE}"
        )
    return combined


def _hearing_changed_fields(
    existing: dict, data: dict, merged: dict,
) -> list[str]:
    """The model fields this edit changes. The slot is judged on the
    RENORMALIZED document (what the model will store), never on the raw
    arguments: a new start keeps the duration, so the end moves too."""
    changed = []
    for key in _HEARING_SLOT_KEYS:
        before, after = existing.get(key), merged.get(key)
        if key == "all_day":
            if bool(before) != bool(after):
                changed.append(key)
        elif _as_utc(before) != _as_utc(after):
            changed.append(key)
    for key, value in data.items():
        if key in _HEARING_SLOT_KEYS or key in (
                "dossier_id", "dossier_file_number", "dossier_title"):
            continue
        before = existing.get(key)
        if key == "reminder_minutes":
            if before != value:
                changed.append(key)
        elif (before or "") != (value or ""):
            changed.append(key)
    return changed


def update_hearing(args: dict) -> dict:
    return run_write("update_hearing", args, lambda: _update_hearing_impl(args))


def _update_hearing_impl(args: dict) -> dict:
    hearing_id = (args.get("hearing_id") or "").strip()
    if not hearing_id:
        raise ToolArgumentError("`hearing_id` est requis.")
    existing = _read_hearing(hearing_id)
    _refuse_undecided_booking(existing)
    if not any(key in args for key in _HEARING_EDIT_KEYS):
        raise ToolArgumentError(
            "Aucun champ à modifier : nommez au moins title, hearing_type, "
            "date, start_time, end_time, all_day, location, court, judge, "
            "modalite, conference_uri, reminder_minutes, notes, "
            "notes_append, status, detach_from_series ou dossier_id."
        )
    if "notes" in args and "notes_append" in args:
        raise ToolArgumentError(
            "`notes` (remplacer) et `notes_append` (ajouter) s'excluent : "
            "un seul par appel. Rien n'a été modifié."
        )
    _refuse_outside_vocabulary(
        args, "hearing_type", hearing_model.VALID_HEARING_TYPES)
    _refuse_outside_vocabulary(args, "status", hearing_model.VALID_STATUSES)

    # EXPLICIT whitelist, presence-based: an absent key is left alone, a
    # present one replaces. Never a server-owned key (source, confirmation,
    # graph_*, the requester, partie_id): the model refuses them outside
    # server_fields, and the series link moves only through unlink_hearing.
    data: dict[str, Any] = {}
    if "title" in args:
        title = _clean_entity_text(args.get("title") or "", "title")
        if not title:
            raise ToolArgumentError("« title » ne peut pas être vide.")
        data["title"] = title
    if "hearing_type" in args:
        data["hearing_type"] = args["hearing_type"]
    for key in _HEARING_TEXT_KEYS:
        if key in args:
            data[key] = _clean_entity_text(args.get(key) or "", key)
    data.update(_hearing_modality_data(args, defaults=False))
    if "status" in args:
        data["status"] = args["status"]
    if "notes" in args:
        data["notes"] = _clean_entity_text(args.get("notes") or "", "notes")
    elif "notes_append" in args:
        data["notes"] = _appended_hearing_notes(existing, args["notes_append"])
    data.update(_hearing_slot_data(args, existing))

    old_dossier = existing.get("dossier_id") or ""
    new_dossier = (
        (args.get("dossier_id") or "").strip() if "dossier_id" in args
        else old_dossier
    )
    moved = new_dossier != old_dossier
    serie_id = str(existing.get("serie_id") or "")
    detaching = bool(args.get("detach_from_series")) and bool(serie_id)
    if moved and serie_id and not detaching:
        raise ToolArgumentError(
            "`dossier_id` refusé : cet événement est une occurrence d'une "
            "série, et une série ne s'étend pas sur plusieurs dossiers. "
            "Détachez-la d'abord — detach_from_series: true, dans le même "
            "appel ou avant. Rien n'a été modifié."
        )

    merged = {**existing, **data}
    hearing_model._renormalize_slot(existing, data, merged)
    changed = _hearing_changed_fields(existing, data, merged)
    if moved:
        changed.append("dossier_id")
    if detaching:
        changed.append("serie_id")
    if _is_confirmed_booking(existing):
        _refuse_locked_booking_change(
            args, changed, source=str(existing.get("source") or "bookings")
        )
    notes_pre: list[str] = []
    if args.get("detach_from_series") and not serie_id:
        notes_pre.append(
            "Cet événement n'appartient à aucune série : detach_from_series "
            "n'avait rien à faire."
        )
    if not changed:
        return _hearing_edit_payload(
            existing, args, dossier=_dossier_for(old_dossier), changed=[],
            moved=False, old_dossier=old_dossier, wrote=False,
            detached=False, previous_serie_id="",
            previous_status=str(existing.get("status") or ""),
            notes=notes_pre,
        )

    # « terminée » records something that HAPPENED: never on a future day
    # (judged on the event as it will be stored, so a reschedule into the
    # future in the same call is caught too).
    if merged.get("status") == "terminée" and (
            "status" in changed or set(_HEARING_SLOT_KEYS) & set(changed)):
        day = hearing_model.occurrence_day(merged)
        if day is not None and day > deadlines.today_mtl():
            raise ToolArgumentError(
                "« status » terminée refusé : l'événement est daté du "
                f"{format_date_fr(day)} — un événement à venir ne peut pas "
                "être dit terminé. Rien n'a été modifié."
            )

    expected = _expected_etag(
        args, existing, tool="update_hearing", subject=_HEARING_SUBJECT)
    target: Optional[dict] = None
    if moved:
        new_dossier, target = _resolve_move(new_dossier)
        # The labels are re-snapshotted from the TARGET — what the phone
        # prints and what the Outlook mirror writes as « N/R ».
        data["dossier_id"] = new_dossier
        data["dossier_file_number"] = target.get("file_number", "")
        data["dossier_title"] = target.get("title", "")

    # The model re-validates the WHOLE merged document: a legacy event with
    # an out-of-vocabulary value fails for a reason invisible in the app.
    # Said here, before any write.
    errors = hearing_model._validate(merged)
    if errors:
        raise ToolArgumentError("; ".join(errors))

    if detaching:
        updated, errors = hearing_model.unlink_hearing(
            hearing_id, data, expected_etag=expected)
    else:
        updated, errors = hearing_model.update_hearing(
            hearing_id, data, expected_etag=expected)
    _raise_if_stale(
        errors, tool="update_hearing", subject=_HEARING_SUBJECT,
        reread=lambda: hearing_model.get_hearing(hearing_id),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))

    payload = _hearing_edit_payload(
        updated, args, dossier=target if moved else _dossier_for(old_dossier),
        changed=changed, moved=moved, old_dossier=old_dossier, wrote=True,
        detached=detaching, previous_serie_id=serie_id if detaching else "",
        previous_status=str(existing.get("status") or ""), notes=notes_pre,
    )
    if detaching:
        log_hearing_series_event(
            "series_unlinked", serie_id,
            hearing_id=hearing_id,
            dossier_id=updated.get("dossier_id") or "",
            ctag_bumped=payload["ctag_bumped"],
            via="mcp",
        )
    return payload


def _hearing_edit_payload(
    doc: dict, args: dict, *, dossier: Optional[dict], changed: list[str],
    moved: bool, old_dossier: str, wrote: bool, detached: bool,
    previous_serie_id: str, previous_status: str, notes: list[str],
) -> dict:
    payload = _entity_write_result(
        "hearing", _hearing_entity(doc), dossier=dossier, dav_exposed=True,
        verb="updated", created=False, wrote=wrote,
        previous_dossier_id=old_dossier,
    )
    bookings = doc.get("source") in hearing_model.RDV_SOURCES
    if not wrote:
        mirror = "unchanged"
    elif bookings:
        mirror = "not_mirrored"
    elif doc.get("status") == "annulée":
        mirror = "removed"
    else:
        mirror = "follows"
    payload.update({
        "changed_fields": changed,
        "moved": moved,
        "detached": detached,
        "previous_serie_id": previous_serie_id,
        "previous_status": previous_status,
        "outlook_mirror": mirror,
    })
    warnings = payload["warnings"]
    if bookings:
        # D10: only its dossier or its notes can have changed — neither is
        # carried by the client's Outlook meeting, so there is no Outlook
        # disagreement to warn about; only an unseen Outlook-side change is.
        divergence = doc.get("bookings_divergence") or {}
        if (isinstance(divergence, dict) and divergence.get("motif")
                and not divergence.get("vu")):
            warnings.append(_BOOKINGS_DIVERGENCE_UNSEEN)
    elif wrote and "status" in changed and doc.get("status") == "annulée":
        warnings.append(_HEARING_CANCELLED)
    elif (wrote and "status" in changed and previous_status == "annulée"
            and doc.get("status") != "annulée"):
        warnings.append(_HEARING_UNCANCELLED)
    if wrote and not bookings:
        # Never on a Bookings rendez-vous: D10 lets a modality or link
        # argument through there only when it resends the STORED value, so
        # the sentence would describe nothing this call did — and its
        # « transmis … à Outlook » is false for an event Athéna never
        # mirrors (the meeting is the client's).
        warnings.extend(_modality_warnings(doc, args))
    warnings.extend(notes)
    if not wrote:
        warnings.append(
            "Toutes les valeurs envoyées étaient déjà enregistrées : rien "
            "n'a été modifié."
        )
    return payload


# ── decide_rendez_vous (WRITE, OUTBOUND — lot 1b L7) ───────────────────

# The service's sentences are Réception's (« rechargez la page », « Ne
# cliquez pas… »). The connector says the same refusals in ITS terms,
# naming the argument that changes the outcome — never the requester.
_RDV_REFUSALS = {
    rendez_vous_service.ANNULE_PAR_LE_CLIENT: (
        "Le client a annulé ce rendez-vous : il ne peut plus être confirmé. "
        "action « refuser » le retire (sans rien envoyer au client). Rien "
        "n'a été écrit."
    ),
    rendez_vous_service.DEJA_REFUSE: (
        "Ce rendez-vous a déjà été refusé : il ne peut plus être confirmé. "
        "Rien n'a été écrit."
    ),
    rendez_vous_service.DEJA_CONFIRME_NE_SE_REFUSE_PLUS: (
        "Ce rendez-vous est déjà confirmé : il ne se refuse plus, et le "
        "connecteur ne l'annule pas non plus. Pour l'annuler, faites-le "
        "dans Outlook — la réunion que le client détient : la "
        "synchronisation Bookings le signale ensuite dans la Réception "
        "(onglet « Rendez-vous »). Rien n'a été écrit."
    ),
    rendez_vous_service.SANS_COURRIEL: (
        "Ce rendez-vous ne porte aucun courriel : aucun contact ne peut y "
        "être lié. Renvoyez l'appel avec lier_partie false pour confirmer "
        "sans contact. Rien n'a été écrit."
    ),
    rendez_vous_service.AUCUN_CONTACT: (
        "Aucun contact ne porte le courriel du demandeur : rien n'a été "
        "confirmé. Renvoyez l'appel avec lier_partie false, ou créez d'abord "
        "le contact (create_partie)."
    ),
    rendez_vous_service.CONTACTS_ILLISIBLES: (
        "Impossible de vérifier quel contact porte ce courriel — réessayez "
        "dans un moment. Rien n'a été écrit."
    ),
}
# The one post-cancellation sentence reworded for a caller that is a model:
# the client HAS been notified; calling again would call Outlook again.
_REFUS_NON_INSCRIT_MCP = (
    "La réunion Outlook a été annulée et le client prévenu, mais le refus "
    "n'a pas pu être inscrit dans Athéna. N'appelez PAS decide_rendez_vous "
    "de nouveau : la prochaine synchronisation Bookings ("
    f"{cron_schedule.cadence_fr('bookings')}) marquera "
    "la demande « annulée par le client », et la réception pourra alors la "
    "retirer."
)
_DECISION_ALREADY_STORED = (
    "Cette décision était déjà enregistrée : rien n'a été écrit, et "
    "personne n'a été contacté."
)
_NO_CONTACT_LINKED = (
    "Aucun contact n'a été lié. Le formulaire d'ouverture de dossier ne "
    "part pas du connecteur : envoyez-le depuis la Réception au besoin."
)
# The race the service resolves in the refusal's favour: confirmed
# elsewhere while Outlook was being asked to cancel (lot 1b, L7 review).
_REFUSED_OVER_A_CONFIRMATION = (
    "Ce rendez-vous a été confirmé ailleurs (application ou autre appel) "
    "pendant ce refus : le refus l'emporte, et le rendez-vous est retiré "
    "du calendrier et du téléphone."
)
_REFUSED_OVER_A_CONFIRMATION_STALE_PHONE = (
    "Le téléphone n'a pas pu être averti de ce retrait : une copie du "
    "rendez-vous peut y rester. Ne réessayez pas — signalez-le au juriste."
)
# Outlook did NOT confirm the cancellation AND the local refusal failed:
# nothing is recorded, and a retry is the right answer — said in the
# connector's words. The service's warnings are Réception's, written for a
# refusal that WAS recorded (« Rendez-vous refusé, mais… »): relayed here
# they contradicted the refusal they sat in (lot 1b, L7 review).
_RDV_GRAPH_THEN_LOCAL_FAILED = {
    rendez_vous_service.ANNULATION_OUTLOOK_ECHOUEE: (
        "Outlook n'a pas pu annuler la réunion — le client n'a donc pas été "
        "prévenu — et le refus n'a pas pu être inscrit dans Athéna : rien "
        "n'a été fait. Réessayez dans un moment avec la même "
        "idempotency_key ; si cet essai est refusé comme « encore en "
        "cours », attendez puis réessayez avec la MÊME clé ; s'il est "
        "refusé comme « interrompu », relisez la demande (list_hearings, "
        "bookings « pending ») et ne recommencez avec une NOUVELLE clé que "
        "si elle y figure encore."
    ),
    rendez_vous_service.ANNULATION_OUTLOOK_INCERTAINE: (
        "L'annulation Outlook a échoué de façon inattendue — elle a PEUT-ÊTRE "
        "eu lieu, et le client été prévenu — et le refus n'a pas pu être "
        "inscrit dans Athéna. Vérifiez la réunion dans Outlook avant de "
        "réessayer."
    ),
}


def _read_rendez_vous(hearing_id: str) -> dict:
    """The request a decision is about, read STRICTLY — a blip must never
    read as « introuvable » about a live reservation."""
    try:
        hearing = hearing_model.get_hearing_strict(hearing_id)
    except Exception:
        raise ToolArgumentError(hearing_model.CONFIRMATION_READ_ERROR)
    if not hearing:
        raise ToolArgumentError(
            f"Rendez-vous introuvable : {hearing_id}. Les demandes en "
            "attente se lisent avec list_hearings (bookings « pending »). "
            "Rien n'a été écrit."
        )
    if hearing.get("source") not in hearing_model.RDV_SOURCES:
        raise ToolArgumentError(
            "Cet événement n'est pas une demande de rendez-vous : "
            "decide_rendez_vous ne s'applique pas — un événement ordinaire "
            "se modifie avec update_hearing. Rien n'a été écrit."
        )
    return hearing


def decide_rendez_vous(args: dict) -> dict:
    return run_write(
        "decide_rendez_vous", args, lambda: _decide_rendez_vous_impl(args)
    )


def _decide_rendez_vous_impl(args: dict) -> dict:
    """Through ``services/rendez_vous`` — the ONE place a Bookings decision
    is taken, Réception's door too, so the two cannot decide two ways.

    What the service guarantees and this handler relies on: the version is
    compared BEFORE the Outlook call (a stale view is refused with nothing
    done, Outlook untouched); the cancellation text is fixed
    (``REFUS_MOTIF`` — no argument here can carry text to the client); the
    local write after a successful cancellation is unconditional, and its
    failure is a warned SUCCESS, never a retryable error — a retry would
    call Outlook again on a cancelled meeting. Such a result is stored
    under the idempotency key (required), so a same-key retry replays it
    instead of re-contacting anyone."""
    hearing_id = (args.get("hearing_id") or "").strip()
    if not hearing_id:
        raise ToolArgumentError("`hearing_id` est requis.")
    action = args.get("action")
    if action not in ("confirmer", "refuser"):
        raise ToolArgumentError(
            "« action » : « confirmer » ou « refuser ». Rien n'a été écrit.")
    if "expected_etag" not in args:
        raise ToolArgumentError(
            "`expected_etag` est requis : prenez-le sur la ligne de la "
            "demande (list_hearings, bookings « pending »). Une décision "
            "part de la version que l'utilisateur a vue — et un refus "
            "prévient le client. Rien n'a été écrit."
        )
    if action == "refuser" and "lier_partie" in args:
        raise ToolArgumentError(
            "`lier_partie` ne s'applique qu'à « confirmer ». Rien n'a été "
            "écrit."
        )
    language = None
    if "language" in args:
        language = args.get("language")
        if language not in ("fr", "en"):
            raise ToolArgumentError(
                "« language » : « fr » ou « en ». Rien n'a été écrit."
            )
    existing = _read_rendez_vous(hearing_id)
    expected = str(args.get("expected_etag") or "")
    if action == "confirmer":
        written, errors, report = rendez_vous_service.confirmer(
            hearing_id, lier_partie=bool(args.get("lier_partie", True)),
            expected_etag=expected,
            language=language,
        )
    else:
        written, errors, report = rendez_vous_service.refuser(
            hearing_id, expected_etag=expected, language=language,
        )
    if errors:
        _raise_if_stale(
            errors, tool="decide_rendez_vous", subject=_RDV_SUBJECT,
            reread=lambda: hearing_model.get_hearing(hearing_id),
        )
        message = " ".join(_RDV_REFUSALS.get(e, e) for e in errors)
        if report.get("graph_attempted"):
            # Outlook was asked and did NOT confirm the cancellation, and
            # the local write failed too: nothing is recorded, and a retry
            # is the right answer (the service's contract). Never the
            # service's own warning, which says « Rendez-vous refusé ».
            message = _RDV_GRAPH_THEN_LOCAL_FAILED.get(
                str(report.get("warning") or ""),
                _RDV_GRAPH_THEN_LOCAL_FAILED[
                    rendez_vous_service.ANNULATION_OUTLOOK_INCERTAINE],
            )
        raise ToolArgumentError(message)
    return _decide_payload(str(action), written or existing, report)


def _decide_payload(action: str, doc: dict, report: dict) -> dict:
    confirming = action == "confirmer"
    changed = bool(report.get("changed"))
    graph_attempted = bool(report.get("graph_attempted"))
    graph_cancelled = bool(report.get("graph_cancelled"))
    local_written = changed if confirming else bool(report.get("local_written"))
    # A refusal concerns no collection — EXCEPT when another tab confirmed
    # the request during the Outlook call: the refusal, written after the
    # cancellation, wins, and the service takes the event back off the
    # phone (tombstone + bump). ctag_bumped false there said « nothing
    # synced » about the one refusal that did (lot 1b, L7 review).
    confirmed_meanwhile = (not confirming) and bool(
        report.get("confirmed_meanwhile"))
    if confirming:
        bumped = changed and bool(report.get("dav_synced"))
    else:
        bumped = confirmed_meanwhile and bool(report.get("dav_left"))
    visible = False
    if bumped:
        dossier = _dossier_for(doc.get("dossier_id"))
        status = dossier.get("status", "") if dossier is not None else None
        visible = status is None or status in ACTIVE_DOSSIER_STATUSES

    warnings: list[str] = []
    service_warning = str(report.get("warning") or "")
    if service_warning == rendez_vous_service.REFUS_NON_INSCRIT:
        warnings.append(_REFUS_NON_INSCRIT_MCP)
    elif service_warning:
        warnings.append(service_warning)
    if not changed and not graph_attempted:
        warnings.append(_DECISION_ALREADY_STORED)
    if confirming and changed and not report.get("partie_liee"):
        warnings.append(_NO_CONTACT_LINKED)
    if confirmed_meanwhile:
        warnings.append(_REFUSED_OVER_A_CONFIRMATION)
        if not report.get("dav_left"):
            warnings.append(_REFUSED_OVER_A_CONFIRMATION_STALE_PHONE)

    is_portail = doc.get("source") == "portail"
    if is_portail and confirming:
        client_notified = bool(changed and (doc.get("attendee_emails") or []))
    elif is_portail:
        client_notified = False
        if changed:
            warnings.append(
                "Demande portail refusée (statut mis à jour sur le portail) : "
                "aucun courriel de refus n'est envoyé par le connecteur — "
                "prévenez le client au besoin."
            )
    else:
        client_notified = graph_cancelled

    all_day = bool(doc.get("all_day"))
    start = _as_utc(doc.get("start_datetime"))
    return {
        "decided": True,
        "entity_type": "hearing",
        "entity": {
            "id": doc.get("id", ""),
            "dossier_id": doc.get("dossier_id") or "",
            "dossier_file_number": doc.get("dossier_file_number", ""),
            "dossier_title": doc.get("dossier_title", ""),
            "label": doc.get("title", ""),
            "date": date_str(start) if all_day else iso_mtl(start),
            "status": str(doc.get("status") or ""),
            "all_day": all_day,
            "confirmation": str(doc.get("confirmation") or ""),
            "etag": concurrency.etag_of(doc),
        },
        "action": action,
        "changed": changed,
        "partie_liee": bool(report.get("partie_liee")),
        "partie_id": str(report.get("partie_id") or ""),
        "local_written": local_written,
        "graph_attempted": graph_attempted,
        "graph_cancelled": graph_cancelled,
        "client_notified": client_notified,
        "cancellation_message": (
            report.get("cancellation_message") or rendez_vous_service.REFUS_MOTIF
            if (graph_cancelled and not is_portail)
            else None
        ),
        "ctag_bumped": bumped,
        "dav_synced": bumped and visible,
        "warnings": warnings,
    }


# ── get_meeting_transcripts (READ) & decide_meeting_transcript (WRITE) ──


def _transcript_row(item: dict) -> dict:
    hid = str(item.get("hearing_id") or item.get("id") or "")
    h = hearing_model.get_hearing(hid) or {}
    start_dt = _as_utc(h.get("start_datetime"))
    hearing_date = (
        start_dt.astimezone(MTL).date().isoformat()
        if isinstance(start_dt, datetime)
        else ""
    )
    hearing_type = str(h.get("hearing_type") or "")
    title = " ".join(str(h.get("title") or "").split()) or "Rencontre Teams"
    suggested_title = f"{title} — {hearing_date}" if hearing_date else title
    suggested_cat = "consultation" if hearing_type == "consultation" else "rencontre"
    v = item.get("versement") if isinstance(item.get("versement"), dict) else {}
    return {
        "hearing_id": hid,
        "status": str(item.get("status") or "a_revoir"),
        "dossier_id": str(item.get("dossier_id") or ""),
        "hearing_title": str(h.get("title") or "Réunion Teams"),
        "hearing_date": hearing_date,
        "hearing_type": hearing_type,
        "client_nom": str(h.get("client_nom") or ""),
        "has_transcript": bool(item.get("has_transcript")),
        "has_insights": bool(item.get("has_insights")),
        "transcript_cue_count": int(item.get("transcript_cue_count") or 0),
        "transcript_speakers": list(item.get("transcript_speakers") or []),
        "transcript_preview": str(item.get("transcript_preview") or ""),
        "copilot_markdown": str(item.get("copilot_markdown") or ""),
        "suggested_dossier_id": str(item.get("dossier_id") or h.get("dossier_id") or ""),
        "suggested_note_category": suggested_cat,
        "suggested_note_title": suggested_title[:200],
        "versement": {
            "note_id": str(v.get("note_id") or ""),
            "transcript_document_id": str(v.get("transcript_document_id") or ""),
            "onedrive_statut": str(v.get("onedrive_statut") or ""),
            "dossier_id": str(v.get("dossier_id") or ""),
            "dossier_file_number": str(v.get("dossier_file_number") or ""),
            "note_category": str(v.get("note_category") or ""),
            "versed_at": iso_mtl(_as_utc(v.get("versed_at"))),
        },
        "captured_at": iso_mtl(_as_utc(item.get("captured_at"))),
        **_stamps(item),
    }


def get_meeting_transcripts(args: dict) -> dict:
    """Read staged Teams WebVTT transcripts & Copilot notes (read-only)."""
    limit = _limit_arg(args, 20)
    hearing_id = (args.get("hearing_id") or "").strip()
    status_filter = args.get("status")
    if status_filter is not None and status_filter not in tr_model.VALID_STATUSES:
        raise ToolArgumentError(
            "`status` doit être « a_revoir », « versee » ou « ecartee »."
        )
    try:
        if hearing_id:
            one = tr_model.get_transcription_strict(hearing_id)
            raw_rows = [one] if one is not None else []
            if status_filter is not None:
                raw_rows = [r for r in raw_rows if r.get("status") == status_filter]
        else:
            effective_status = (
                str(status_filter)
                if status_filter is not None
                else tr_model.STATUS_A_REVOIR
            )
            raw_rows = tr_model.list_transcriptions_strict(status=effective_status)
    except Exception:
        raise ToolArgumentError(
            "Lecture des transcriptions impossible — réessayez dans un moment."
        )
    truncated = len(raw_rows) > limit
    page = raw_rows[:limit]
    return _list_payload([_transcript_row(r) for r in page], truncated)


def decide_meeting_transcript(args: dict) -> dict:
    return run_write(
        "decide_meeting_transcript",
        args,
        lambda: _decide_meeting_transcript_impl(args),
    )


def _decide_meeting_transcript_impl(args: dict) -> dict:
    hearing_id = (args.get("hearing_id") or "").strip()
    if not hearing_id:
        raise ToolArgumentError("`hearing_id` est requis. Rien n'a été écrit.")
    action = args.get("action")
    if action not in ("verser", "ecarter"):
        raise ToolArgumentError(
            "« action » : « verser » ou « ecarter ». Rien n'a été écrit."
        )
    if "expected_etag" not in args:
        raise ToolArgumentError(
            "`expected_etag` est requis (prenez-le depuis get_meeting_transcripts). "
            "Rien n'a été écrit."
        )
    expected = str(args.get("expected_etag") or "")

    try:
        existing = tr_model.get_transcription_strict(hearing_id)
    except Exception:
        raise ToolArgumentError(
            f"{concurrency.READ_UNAVAILABLE_ERROR} Rien n'a été écrit."
        )
    if existing is None:
        raise ToolArgumentError(
            f"Transcription introuvable : {hearing_id}. Rien n'a été écrit."
        )

    pre_status = str(existing.get("status") or "")
    verser_fields = ("dossier_id", "note_title", "note_category", "copilot_markdown")
    warnings: list[str] = []

    if action == "ecarter":
        for bad_key in verser_fields:
            if bad_key in args:
                raise ToolArgumentError(
                    f"`{bad_key}` ne s'applique qu'à « verser ». Rien n'a été écrit."
                )
        written, errors = transcription_reunion_service.ecarter_transcription(
            hearing_id, expected_etag=expected
        )
        if not errors and pre_status == tr_model.STATUS_ECARTEE:
            warnings.append(
                "Cette transcription était déjà écartée : rien n'a été écrit."
            )
        changed = (not errors) and (pre_status != tr_model.STATUS_ECARTEE)
        ctag_bumped = False
    else:
        dossier_id = (args.get("dossier_id") or "").strip()
        note_title = (args.get("note_title") or "").strip()
        note_category = (args.get("note_category") or "").strip()
        if not dossier_id:
            raise ToolArgumentError(
                "`dossier_id` est requis pour « verser ». Rien n'a été écrit."
            )
        if not note_title:
            raise ToolArgumentError(
                "`note_title` est requis pour « verser ». Rien n'a été écrit."
            )
        if note_category not in ("consultation", "rencontre"):
            raise ToolArgumentError(
                "`note_category` doit valoir « consultation » ou « rencontre » "
                "pour « verser ». Rien n'a été écrit."
            )
        markdown_content = (
            str(args["copilot_markdown"])
            if "copilot_markdown" in args
            else str(existing.get("copilot_markdown") or "")
        )
        try:
            uid = storage_identity.require_uid(Config.AUTHORIZED_USER_EMAIL)
        except storage_identity.StorageIdentityUnavailable as exc:
            raise ToolArgumentError(storage_identity.public_message(exc)) from exc
        written, errors, warnings = transcription_reunion_service.verser_transcription(
            hearing_id,
            dossier_id=dossier_id,
            note_title=note_title,
            note_category=note_category,
            markdown_content=markdown_content,
            expected_etag=expected,
            user_id=uid,
            category_source="mcp",
        )
        changed = (not errors) and (pre_status != tr_model.STATUS_VERSEE)
        ctag_bumped = changed and not any("DavX5" in w for w in warnings)

    if errors:
        _raise_if_stale(
            errors,
            tool="decide_meeting_transcript",
            subject="la transcription",
            reread=lambda: tr_model.get_transcription(hearing_id),
        )
        raise ToolArgumentError(" ".join(errors))

    final_doc = written or existing
    v = (
        final_doc.get("versement")
        if isinstance(final_doc.get("versement"), dict)
        else {}
    )
    filed_dossier_id = str(v.get("dossier_id") or final_doc.get("dossier_id") or "")
    visible = False
    if ctag_bumped and filed_dossier_id:
        dossier = _dossier_for(filed_dossier_id)
        d_status = dossier.get("status", "") if dossier is not None else None
        visible = d_status is None or d_status in ACTIVE_DOSSIER_STATUSES
    return {
        "decided": True,
        "entity_type": "meeting_transcript",
        "entity": {
            "id": hearing_id,
            "status": str(final_doc.get("status") or ""),
            "dossier_id": filed_dossier_id,
            "dossier_file_number": str(v.get("dossier_file_number") or ""),
            "note_id": str(v.get("note_id") or ""),
            "note_category": str(v.get("note_category") or ""),
            "transcript_document_id": str(v.get("transcript_document_id") or ""),
            "onedrive_statut": str(v.get("onedrive_statut") or ""),
            "etag": concurrency.etag_of(final_doc),
        },
        "hearing_id": hearing_id,
        "action": str(action),
        "changed": changed,
        "ctag_bumped": ctag_bumped,
        "dav_synced": ctag_bumped and visible,
        "warnings": list(warnings),
    }


# ── 25-26. Helpers de création temps / déboursés (partagés par *_bulk) ──

def _time_entry_create_data(
    args: dict, dossier_id: str, dossier: dict,
) -> dict:
    """The model payload of ONE new time entry, every rule of
    ``create_time_entry`` applied — and the ONE place they live:
    ``create_time_entries_bulk`` builds each of its rows through it, so a
    row of a batch and a single entry cannot drift. *dossier* is the
    already-resolved target (resolved FIRST, the create_note rule)."""
    description = _clean_entity_text(
        args.get("description") or "", "description"
    )
    if not description:
        raise ToolArgumentError("`description` est requise.")
    when = _write_date(args, "date", required=True)
    hours = _clean_hours(args.get("hours"))
    billable = bool(args.get("billable", True))
    rate = args.get("rate_cents")
    if rate is None:
        # The dossier's hourly rate is the natural default — the same one
        # the web form prefills.
        rate = int(dossier.get("hourly_rate") or 0)

    phase, sous_phase = _resolve_phase_pair(args)

    # No provenance TEXT: descriptions print verbatim on invoices, and a
    # provenance sentence would leak into a client-facing billing
    # narrative. The stored created_via field carries it instead.
    data = {
        "dossier_id": dossier_id,
        "dossier_file_number": dossier.get("file_number", ""),
        "dossier_title": dossier.get("title", ""),
        "date": when,
        "description": description,
        "hours": hours,
        "rate": int(rate),
        "billable": billable,
        "phase": phase,
        "sous_phase": sous_phase,
        "invoiced": False,
        "created_via": "mcp",
    }
    _apply_legacy_ref(args, data, "timeentries")
    return data


def _created_time_entry_entity(doc: dict) -> dict:
    """The ``entity`` of a created time entry — create_time_entry's, and
    each row of create_time_entries_bulk's ``entities``."""
    row = {
        "id": doc.get("id", ""),
        "dossier_id": doc.get("dossier_id", ""),
        "dossier_file_number": doc.get("dossier_file_number", ""),
        "dossier_title": doc.get("dossier_title", ""),
        "label": doc.get("description", ""),
        "date": date_str(doc.get("date")),
        "hours": float(doc.get("hours") or 0),
        "billable": bool(doc.get("billable")),
        "phase": doc.get("phase", ""),
        "sous_phase": doc.get("sous_phase", ""),
        # The etag AS STORED: update_time_entry's `expected_etag` text
        # sends the caller to « the last write result ».
        "etag": concurrency.etag_of(doc),
    }
    _money(row, "rate", doc.get("rate", 0))
    _money(row, "amount", doc.get("amount", 0))
    return row


def _expense_create_data(
    args: dict, dossier_id: str, dossier: dict,
) -> dict:
    """The model payload of ONE new disbursement, every rule of
    ``create_expense`` applied — shared with ``create_expenses_bulk``, the
    :func:`_time_entry_create_data` twin."""
    description = _clean_entity_text(
        args.get("description") or "", "description"
    )
    if not description:
        raise ToolArgumentError("`description` est requise.")
    when = _write_date(args, "date", required=True)
    amount = int(args.get("amount_cents") or 0)
    if amount <= 0:
        raise ToolArgumentError(
            "`amount_cents` doit être un montant positif en cents."
        )

    phase, sous_phase = _resolve_phase_pair(args)

    data = {
        "dossier_id": dossier_id,
        "dossier_file_number": dossier.get("file_number", ""),
        "dossier_title": dossier.get("title", ""),
        "date": when,
        "description": description,
        "category": args.get("category") or "autre",
        "amount": amount,
        "taxable": bool(args.get("taxable", True)),
        "phase": phase,
        "sous_phase": sous_phase,
        "invoiced": False,
        "created_via": "mcp",
    }
    _apply_legacy_ref(args, data, "expenses")
    return data


def _created_expense_entity(doc: dict) -> dict:
    """The ``entity`` of a created disbursement — create_expense's, and
    each row of create_expenses_bulk's ``entities``."""
    row = {
        "id": doc.get("id", ""),
        "dossier_id": doc.get("dossier_id", ""),
        "dossier_file_number": doc.get("dossier_file_number", ""),
        "dossier_title": doc.get("dossier_title", ""),
        "label": doc.get("description", ""),
        "date": date_str(doc.get("date")),
        "category": doc.get("category", ""),
        "taxable": bool(doc.get("taxable")),
        "phase": doc.get("phase", ""),
        "sous_phase": doc.get("sous_phase", ""),
        "etag": concurrency.etag_of(doc),   # as stored; see create_time_entry
    }
    _money(row, "amount", doc.get("amount", 0))
    return row


# ── 26b. create_time_entries_bulk / create_expenses_bulk (WRITE) ─────────
#
# One import made 61 separate create_time_entry calls, and create_time_entry
# → create_time_entry was the most frequent same-tool pair in 30 days of
# logs. The batch form writes up to ENTRY_BULK_MAX rows in ONE call, ALL OR
# NOTHING — unlike the phase reclassifiers, whose rows are independent
# edits reported one by one. A batch of billable rows that half-landed
# would leave the caller to find which half — a duplicate the next invoice
# sweeps, or a hole in the fee journal —, and no tool here can delete the
# extra half. So every row is built FIRST, through the single tool's own
# builder (_time_entry_create_data / _expense_create_data), and one refused
# row refuses the whole call, each bad row named by its 0-based index
# (`entries[3]` — the path validate_args gives an item, and
# `entries[3].hours` one of its fields since this lot: it named a field bare
# before, and the schema check runs FIRST on the MCP path, so the row of the
# commonest faults — a missing field, hours out of bounds, a phase off the
# list — went unnamed; also the `clients[i]` / `operations[i]` refusals).
# Then ONE model call writes them in one Firestore batch. idempotency_key
# is REQUIRED (money: a retry without it would be a second batch the next
# invoice sweeps).


def _bulk_row_dossier(item: dict, cache: dict) -> tuple[str, dict]:
    """A row's dossier, resolved STRICTLY and read once per distinct id.

    The refusal is cached with the dossier, so fifty rows naming one
    unknown id cost one read and carry the same message — the SAME
    exception, re-raised, so its literal reason code travels with it."""
    dossier_id = (item.get("dossier_id") or "").strip()
    cached = cache.get(dossier_id) if dossier_id else None
    if isinstance(cached, ToolArgumentError):
        raise cached
    if cached is not None:
        return dossier_id, cached
    try:
        resolved_id, dossier = _resolve_write_dossier(item, required=True)
    except ToolArgumentError as exc:
        if dossier_id:
            cache[dossier_id] = exc
        raise
    cache[resolved_id] = dossier
    return resolved_id, dossier


def _create_rows_bulk_impl(
    args: dict,
    *,
    entity_type: str,
    build: Callable[[dict, str, dict], dict],
    bulk_create: Callable[[list[dict]], tuple[list[dict], list[str]]],
    entity_builder: Callable[[dict], dict],
    reread: str,
    nothing_written: str,
) -> dict:
    """Shared body of the two bulk creators — validate EVERY row, refuse the
    whole call naming each bad one, then write all rows atomically."""
    items = args.get("entries")
    if not isinstance(items, list) or not items:
        raise ToolArgumentError("`entries` doit contenir au moins une ligne.")
    if len(items) > ENTRY_BULK_MAX:
        raise ToolArgumentError(
            f"`entries` est plafonné à {ENTRY_BULK_MAX} lignes par appel "
            f"({len(items)} reçues). {nothing_written} Découpez le lot."
        )

    dossiers: dict[str, Any] = {}
    payloads: list[dict] = []
    refusals: list[tuple[int, str]] = []
    legacy_refs: dict[str, int] = {}
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            refusals.append((index, "chaque ligne doit être un objet."))
            continue
        # _apply_legacy_ref queries the STORED rows; two rows of the same
        # batch bearing one reference would both pass it. The duplicate is
        # read off the RAW row, before its build, and the FIRST row naming a
        # reference claims it whether or not that row builds: registered
        # only on a successful build, a reference whose first row was refused
        # for another reason (hours 0.333) let its later twin through
        # unnamed — the caller fixed row 0, resent the batch, and only then
        # learnt of row 2, against « corrigez chaque ligne nommée ».
        try:
            ref = _legacy_ref_of(item)
        except ToolArgumentError:
            ref = ""        # the build below refuses the field itself
        duplicate = False
        if ref:
            first = legacy_refs.setdefault(ref, index)
            if first != index:
                duplicate = True
                refusals.append((index, (
                    f"La référence d'origine « {ref} » figure déjà à "
                    f"`entries[{first}]` de ce lot — une référence désigne "
                    "UN enregistrement.")))
        try:
            dossier_id, dossier = _bulk_row_dossier(item, dossiers)
            data = build(item, dossier_id, dossier)
        except ToolArgumentError as exc:
            # A store that failed is not a row to fix: the whole call stops
            # under its own reason (the stop-the-batch signal), nothing
            # written.
            if exc.reason == "read_unavailable" or exc.keep_claim:
                raise
            # A duplicate row is still built, so its OTHER fault is named
            # in the same refusal rather than on the next attempt.
            refusals.append((index, str(exc)))
            continue
        if not duplicate:
            payloads.append(data)

    if refusals:
        # Rows, not messages: a duplicate row that also fails its build
        # carries two.
        bad_rows = len({index for index, _msg in refusals})
        raise ToolArgumentError(
            f"{nothing_written} {bad_rows} ligne(s) sur {len(items)} "
            "refusée(s) — le lot s'écrit en entier ou pas du tout. Corrigez "
            "chaque ligne nommée (position à partir de 0) et renvoyez le lot "
            "ENTIER : "
            + " ; ".join(f"`entries[{i}]` : {msg}" for i, msg in refusals)
        )

    docs, errors = bulk_create(payloads)
    _raise_if_outcome_uncertain(errors, reread=reread)
    if errors:
        raise ToolArgumentError("; ".join(errors))
    entities = [entity_builder(doc) for doc in docs]

    try:
        from utils.logging_setup import log_mcp_event

        # `mcp_write` fires with entity_id: None — a batch has no single
        # entity — so the counts live here (the mcp_phase_bulk precedent).
        # COUNTS and ids-when-shaped only: never a description, never an
        # amount.
        distinct = {e.get("dossier_id") or "" for e in entities}
        shaped = loggable_id(next(iter(distinct))) if len(distinct) == 1 else ""
        log_mcp_event(
            "mcp_entry_bulk", "success",
            entity_type=entity_type, requested=len(items),
            created=len(entities), dossiers=len(distinct),
            **({"dossier_id": shaped} if shaped else {}),
        )
    except Exception:
        log_unexpected("mcp_entry_bulk logging failed")
    return {
        "created": True,
        "entity_type": entity_type,
        "count": len(entities),
        "entities": entities,
        "warnings": [],
    }


def create_time_entries_bulk(args: dict) -> dict:
    return run_write(
        "create_time_entries_bulk", args,
        lambda: _create_rows_bulk_impl(
            args,
            entity_type="time_entry",
            build=_time_entry_create_data,
            bulk_create=time_entry_model.create_time_entries_bulk,
            entity_builder=_created_time_entry_entity,
            reread="list_time_entries",
            nothing_written="Aucune entrée de temps n'a été enregistrée.",
        ),
    )


def create_expenses_bulk(args: dict) -> dict:
    return run_write(
        "create_expenses_bulk", args,
        lambda: _create_rows_bulk_impl(
            args,
            entity_type="expense",
            build=_expense_create_data,
            bulk_create=expense_model.create_expenses_bulk,
            entity_builder=_created_expense_entity,
            reread="list_expenses",
            nothing_written="Aucun déboursé n'a été enregistré.",
        ),
    )


# ════════════════════════════════════════════════════════════════════════
# WP17 — dossier mutators: fill-only-if-empty + append-only recorders.
# Dossiers are NOT DAV-exposed — no CTag anywhere below.
# ════════════════════════════════════════════════════════════════════════

# The complete_dossier whitelist with each field's coercion kind.
# NOTHING else is addressable — not status, not parties, not labels.
_COMPLETABLE_FIELDS: dict[str, str] = {
    "domaine": "str",
    "action": "str",
    "action_precision": "str",
    "sommaire": "str",
    "mandate_type": "str",
    "court_file_number": "str",
    "prescription_type": "str",
    "fee_type": "str",
    "fee_notes": "str",
    "valeur": "cents",
    "hourly_rate": "cents",
    "flat_fee": "cents",
    "contingency_percent": "basis_points",
    "droit_action_date": "date",
    "date_avis": "date",
    "prise_action_date": "date",
}


# Fields where 0 is a REAL value, not an unset one. A pro bono or aide
# juridique dossier has an hourly rate of zero, and refusing it would both
# block the import and poison every time entry created afterwards —
# create_time_entry defaults rate_cents to the dossier's rate, so the file
# would silently bill at the model default of 300 $/h.
_ZERO_MEANINGFUL = frozenset({"hourly_rate"})


def _coerce_completable(
    field: str,
    kind: str,
    raw: Any,
    *,
    allow_zero: bool = False,
    limit: Optional[int] = None,
):
    if kind == "date":
        d = _parse_iso_date(str(raw), field)
        return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    if kind in ("cents", "basis_points"):
        value = int(raw)
        floor = 0 if allow_zero else 1
        if value < floor:
            raise ToolArgumentError(
                f"`{field}` doit être un entier "
                + ("positif ou nul." if allow_zero else "positif.")
            )
        return value
    return _clean_entity_text(str(raw), field, limit)


def _is_unset(current: Any, default: Any) -> bool:
    """« Empty » ≡ absent, empty, or still equal to the model default."""
    if current is None or current == "":
        return True
    return current == default


# The recorders' stale subject. A trust entry regenerates the dossier's
# etag too, so a movement of the client's funds since the read also
# refuses a recorder — the refusal is right (the stored record changed)
# and re-reading is the whole remedy, as for update_dossier.
_DOSSIER_CHANGED = "Ce dossier a été modifié"


# ── 27. complete_dossier (WRITE, fill-only-if-empty) ────────────────────

def complete_dossier(args: dict) -> dict:
    return run_write(
        "complete_dossier", args, lambda: _complete_dossier_impl(args)
    )


def _complete_dossier_impl(args: dict) -> dict:
    dossier_id, dossier = _resolve_write_dossier(args, required=True)
    defaults = dossier_model.field_defaults()

    updates: dict[str, Any] = {}
    conflicts: list[str] = []
    identical: list[str] = []
    for field, kind in _COMPLETABLE_FIELDS.items():
        if field not in args or args[field] in (None, ""):
            continue
        supplied = _coerce_completable(field, kind, args[field])
        current = dossier.get(field, defaults.get(field))
        if not _is_unset(current, defaults.get(field)):
            if current == supplied:
                identical.append(field)     # harmless no-op — skip quietly
            else:
                conflicts.append(field)
            continue
        updates[field] = supplied

    if conflicts:
        # ATOMIC refusal: a partial fill would leave the caller guessing
        # which half happened. « Add missing fields » never overwrites —
        # replacing a non-empty value is update_dossier's job (since lot Q;
        # this text still sent the caller to the application until lot 1b's
        # text sweep).
        raise ToolArgumentError(
            "Champs déjà renseignés (complete_dossier n'écrase jamais) : "
            + ", ".join(sorted(conflicts))
            + ". Rien n'a été écrit. Retirez-les de l'appel ; pour remplacer "
            "une valeur, c'est update_dossier, avec l'accord de l'avocat."
        )
    if not updates:
        raise ToolArgumentError(
            "Aucun champ à compléter : "
            + (
                "les champs fournis portent déjà ces valeurs."
                if identical
                else "fournissez au moins un champ du dictionnaire "
                "complete_dossier."
            )
        )

    # Filling the court file number mirrors the web form's parse step: the
    # judicial metadata derives from the number, and filling one without
    # the other would leave a dossier citing a number its own cards cannot
    # explain. Derived fields obey the same fill-only rule.
    if "court_file_number" in updates and (
        dossier.get("forum_type", "judiciaire") == "judiciaire"
    ):
        derived = _derive_court_metadata(updates["court_file_number"])
        for key, value in derived.items():
            if value in ("", None, False):
                continue
            if _is_unset(dossier.get(key, defaults.get(key)), defaults.get(key)):
                updates[key] = value

    def _payload(doc: dict) -> dict:
        derived_p = dossier_model.derive_prescription(doc)
        return {
            "completed": True,
            "entity_type": "dossier",
            "dossier_id": dossier_id,
            "file_number": doc.get("file_number", ""),
            "title": doc.get("title", ""),
            "fields_set": sorted(updates),
            "fields_already_identical": sorted(identical),
            "prescription_date": date_str(_as_utc(doc.get("prescription_date"))),
            "prescription_status": derived_p["status"],
            "warnings": [],
            # The dossier's etag AS STORED (review correction, lot 0a): a
            # following update_dossier presents it instead of re-reading.
            "dossier_etag": concurrency.etag_of(doc),
        }


    # Compare-and-set against the dossier read above (plan rule 3): the
    # fill-only-if-empty verdict was reached on THAT read, so a value set
    # in between must refuse the fill, never be overwritten by it.
    updated, errors = dossier_model.update_dossier(
        dossier_id, updates, expected_etag=concurrency.etag_of(dossier)
    )
    _raise_if_stale(
        errors, tool="complete_dossier", subject=_DOSSIER_CHANGED,
        reread=lambda: dossier_model.get_dossier(dossier_id),
        readers=("get_dossier",),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))
    return _payload(updated)


# ── 28. record_signification (WRITE, append-only) ───────────────────────

def record_signification(args: dict) -> dict:
    return run_write(
        "record_signification", args,
        lambda: _record_signification_impl(args),
    )


def _record_signification_impl(args: dict) -> dict:
    dossier_id, dossier = _resolve_write_dossier(args, required=True)
    # EXPLICIT whitelist entry; the model's _normalize_significations
    # validates partie-on-dossier / mode / date and the supersede chain.
    entry = {
        "partie_id": (args.get("partie_id") or "").strip(),
        "date": (args.get("date") or "").strip(),
        "mode": args.get("mode") or "huissier",
        "huissier_id": (args.get("huissier_id") or "").strip(),
        "pv_document_id": (args.get("pv_document_id") or "").strip(),
        "superseded_by": "",
        "confirmee": bool(args.get("confirmee")),
    }
    existing = [
        dict(s) for s in (dossier.get("significations") or [])
        if isinstance(s, dict)
    ]
    superseded_id = (args.get("supersedes") or "").strip()

    scratch = {**dossier, "significations": existing + [entry]}
    errors = dossier_model._normalize_significations(scratch)
    if errors:
        raise ToolArgumentError("; ".join(errors))
    cleaned = scratch["significations"]
    # The freshly-appended entry is the one whose id none of the EXISTING
    # entries carried.
    known = {s.get("id") for s in existing}
    new_entry = next(s for s in cleaned if s.get("id") not in known)
    if superseded_id:
        # « supersedes » points at the PRIOR signification this one
        # replaces (the corrected-second-PV case) — recorded on the OLD
        # entry as superseded_by, per the model's chain direction.
        target = next(
            (s for s in cleaned if s.get("id") == superseded_id), None
        )
        if target is None:
            raise ToolArgumentError(
                f"Signification à remplacer introuvable : {superseded_id}. "
                "Lisez get_dossier pour les ids des significations."
            )
        target["superseded_by"] = new_entry["id"]

    def _payload(entry_doc: dict) -> dict:
        return _entity_write_result(
            "signification",
            {
                "id": entry_doc.get("id", ""),
                "dossier_id": dossier_id,
                "dossier_file_number": dossier.get("file_number", ""),
                "dossier_title": dossier.get("title", ""),
                "label": dossier_model.SIGNIFICATION_MODE_LABELS.get(
                    entry_doc.get("mode", ""), entry_doc.get("mode", "")
                ),
                "date": date_str(_as_utc(entry_doc.get("date"))),
                "partie_id": entry_doc.get("partie_id", ""),
                "mode": entry_doc.get("mode", ""),
                "confirmee": bool(entry_doc.get("confirmee")),
            },
            dossier=dossier, dav_exposed=False,
            verb="recorded",
        )

    # Compare-and-set against the dossier read above (plan rule 3):
    # `cleaned` is THAT read's register plus the new entry, written back
    # whole — two parallel calls used to each append to the same read, and
    # the second silently erased the first one's signification.
    updated, errors = dossier_model.update_dossier(
        dossier_id, {"significations": cleaned},
        expected_etag=concurrency.etag_of(dossier),
    )
    _raise_if_stale(
        errors, tool="record_signification", subject=_DOSSIER_CHANGED,
        reread=lambda: dossier_model.get_dossier(dossier_id),
        readers=("get_dossier",),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))
    stored = next(
        (s for s in updated.get("significations", [])
         if s.get("id") == new_entry["id"]),
        new_entry,
    )
    result = _payload(stored)
    # Top-level, never inside the entity (an array entry has no etag).
    result["dossier_etag"] = concurrency.etag_of(updated)
    return result


# ── 29. record_prescription_event (WRITE, append-only) ──────────────────

def record_prescription_event(args: dict) -> dict:
    return run_write(
        "record_prescription_event", args,
        lambda: _record_prescription_event_impl(args),
    )


def _record_prescription_event_impl(args: dict) -> dict:
    dossier_id, dossier = _resolve_write_dossier(args, required=True)
    entry = {
        "type": args.get("type") or "",
        "date": (args.get("date") or "").strip(),
        "end_date": (args.get("end_date") or "").strip(),
        "reference": (args.get("reference") or "").strip(),
        "document_id": (args.get("document_id") or "").strip(),
    }
    existing = [
        dict(e) for e in (dossier.get("prescription_events") or [])
        if isinstance(e, dict)
    ]
    scratch = {
        **dossier,
        "prescription_events": existing + [entry],
    }
    errors = dossier_model._normalize_prescription_events(scratch)
    if errors:
        raise ToolArgumentError("; ".join(errors))
    cleaned = scratch["prescription_events"]
    known = {e.get("id") for e in existing}
    new_entry = next(e for e in cleaned if e.get("id") not in known)

    def _payload(entry_doc: dict, doc_for_derivation: dict) -> dict:
        derived = dossier_model.derive_prescription(doc_for_derivation)
        result = _entity_write_result(
            "prescription_event",
            {
                "id": entry_doc.get("id", ""),
                "dossier_id": dossier_id,
                "dossier_file_number": dossier.get("file_number", ""),
                "dossier_title": dossier.get("title", ""),
                "label": dossier_model.PRESCRIPTION_EVENT_LABELS.get(
                    entry_doc.get("type", ""), entry_doc.get("type", "")
                ),
                "date": date_str(_as_utc(entry_doc.get("date"))),
                "type": entry_doc.get("type", ""),
                "reference": entry_doc.get("reference", ""),
            },
            dossier=dossier, dav_exposed=False,
            verb="recorded",
        )
        # The point of recording the event: what the delay looks like NOW.
        result["prescription_status"] = derived["status"]
        result["prescription_date_effective"] = date_str(
            _as_utc(derived["date_effective"])
        )
        return result

    # Compare-and-set, for the reason record_signification gives: the
    # register is written back whole from this handler's read.
    updated, errors = dossier_model.update_dossier(
        dossier_id, {"prescription_events": cleaned},
        expected_etag=concurrency.etag_of(dossier),
    )
    _raise_if_stale(
        errors, tool="record_prescription_event", subject=_DOSSIER_CHANGED,
        reread=lambda: dossier_model.get_dossier(dossier_id),
        readers=("get_dossier",),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))
    stored = next(
        (e for e in updated.get("prescription_events", [])
         if e.get("id") == new_entry["id"]),
        new_entry,
    )
    result = _payload(stored, updated)
    result["dossier_etag"] = concurrency.etag_of(updated)
    return result


# ── 33. complete_task (WRITE — the CLOSING status change; reopen_task reopens) ──

# Terminal states plus « en_cours ». `à_faire` is refused: it is a full
# reopen, and update_task clears completed_date on it.
_COMPLETABLE_STATUSES = ("terminée", "annulée", "en_cours")
_TERMINAL_STATUSES = ("terminée", "annulée")


def _linked_step(task: dict) -> Optional[dict]:
    """Best-effort lookup of the protocol step this task is linked from.

    A linked task and its step share a dossier (``create_linked_tasks``
    copies dossier_id, and since lot 1a ``models/task.update_task``
    refuses to move a step-linked task away), so one indexed query finds
    it — no unbounded scan, and zero cost for a « Général » task.
    Best-effort by construction: a task moved between dossiers before that
    rule would evade it (``protocol.find_step_for_task``'s firm-wide
    fallback still reaches it — the MODEL's cascade uses it), which is why
    the result is DISCLOSED as an observation and never presented as a
    guarantee, and why the tool description says where it looks. Lot 1a
    planned to switch this lookup to ``find_step_for_task``; lot 1b kept it
    (the fallback streams every actif protocol of the firm, a second time
    for each completion, and pays it for every « Général » task this
    lookup costs nothing for) — ``reopen_task``, whose feasibility the
    model decides BEFORE the write, is the one that reads through it.
    """
    dossier_id = task.get("dossier_id") or ""
    if not dossier_id:
        return None
    try:
        protocol = protocol_model.get_protocol_for_dossier(
            dossier_id, active_only=True
        )
    except Exception:
        return None
    if not protocol:
        return None
    for step in protocol.get("steps", []) or []:
        if step.get("linked_task_id") == task.get("id"):
            return {"protocol": protocol, "step": step}
    return None


def _reread_step(protocol_id: str, step_id: str) -> tuple[str, bool]:
    """Re-read the step and its protocol AFTER the write; report reality.

    ``_sync_protocol_step`` swallows every exception, so a PREDICTED
    « complété » could be a lie. One keyed read is the difference between
    reporting what happened and reporting what should have happened.
    Returns (step_status, protocol_closed).
    """
    try:
        protocol = protocol_model.get_protocol(protocol_id)
    except Exception:
        return "", False
    if not protocol:
        return "", False
    closed = protocol.get("status") == "complété"
    for step in protocol.get("steps", []) or []:
        if step.get("id") == step_id:
            return step.get("status", ""), closed
    return "", closed


def complete_task(args: dict) -> dict:
    return run_write(
        "complete_task", args, lambda: _complete_task_impl(args)
    )


def _complete_task_impl(args: dict) -> dict:
    task_id = (args.get("task_id") or "").strip()
    if not task_id:
        raise ToolArgumentError("`task_id` is required.")
    new_status = args.get("status") or "terminée"
    if new_status not in _COMPLETABLE_STATUSES:
        raise ToolArgumentError(
            "`status` must be one of: "
            + ", ".join(_COMPLETABLE_STATUSES)
            + ". Reopening a task to « à_faire » is reopen_task."
        )

    task = _read_for_write(task_model.get_task_strict, task_id,
                           unreadable=_TASK_UNREADABLE)
    if not task:
        raise ToolArgumentError(
            f"Tâche introuvable : {task_id}. Vérifiez l'identifiant avec "
            "list_tasks — aucune tâche n'a été modifiée."
        )
    current = task.get("status", "")

    # Already in the requested state: report it and write NOTHING. No model
    # call, so no cascade, no CTag churn — which is what makes a scheduled
    # job safe to replay.
    if current == new_status:
        return _complete_task_payload(
            task, task, new_status, current,
            already=True, effect=_no_effect(),
        )

    # Already in the OTHER terminal state: refuse. Silently converting a
    # cancellation into a completion rewrites what the lawyer decided.
    if current in _TERMINAL_STATUSES and new_status in _TERMINAL_STATUSES:
        raise ToolArgumentError(
            f"Cette tâche est déjà « {current} ». La faire passer à "
            f"« {new_status} » réécrirait une décision : faites-le dans "
            "l'application si c'est voulu. Rien n'a été modifié."
        )

    # Closed → « en_cours » is a REOPEN, and it cascades: the model reverts
    # the linked protocol step (and completed_date). Reopening is its own
    # tool since lot 1b — reopen_task, which refuses BEFORE writing when the
    # step cannot follow and names the cancellation it would undo — so this
    # one stays a closing tool and says where to go.
    if current in _TERMINAL_STATUSES and new_status == "en_cours":
        raise ToolArgumentError(
            f"Cette tâche est close (« {current} ») : la remettre "
            "« en_cours » la rouvrirait — c'est l'outil reopen_task. Rien "
            "n'a été modifié."
        )

    data: dict[str, Any] = {"status": new_status}
    note = (args.get("completion_note") or "").strip()
    if note:
        stamp = f"\n\n*{_STATUS_STAMP[new_status]} par Claude le {_today_mtl()}*\n"
        combined = (task.get("description", "") or "") + stamp + note
        # Checked on the COMBINED string, not on the note alone: the model's
        # _sanitize_data truncates at the 2000-char task ceiling with no
        # exception and no flag, so a silent cut would land on the lawyer's
        # own earlier text.
        data["description"] = _clean_entity_text(combined, "completion_note")

    # The model guard, repeated so the refusal names its field (the dry run
    # this once served left the protocol 2026-08-27): update_task
    # re-validates the WHOLE merged document, so a legacy task carrying an
    # out-of-vocabulary category fails for a reason invisible in the
    # application.
    preview = {**task, **data}
    errors = task_model._validate(preview)
    if errors:
        raise ToolArgumentError("; ".join(errors))

    before = _linked_step(task)

    # Compare-and-set against the task read above (plan rule 3): every
    # verdict here — same state, the other terminal state, a reopen — and
    # the combined description were reached on THAT read. A cancellation
    # made in the application in between used to be silently turned into a
    # completion; it is now refused, and nothing is written (so no cascade).
    updated, errors = task_model.update_task(
        task_id, data, expected_etag=concurrency.etag_of(task)
    )
    _raise_if_stale(
        errors, tool="complete_task", subject="Cette tâche a été modifiée",
        reread=lambda: task_model.get_task(task_id), readers=("list_tasks",),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))

    effect = _no_effect()
    if before is not None:
        effect.update({
            "checked": True,
            "linked_step_found": True,
            "protocol_id": before["protocol"].get("id", ""),
            "step_id": before["step"].get("id", ""),
            "step_title": before["step"].get("title", ""),
            "step_status_before": before["step"].get("status", ""),
        })
        after, closed = _reread_step(
            before["protocol"].get("id", ""), before["step"].get("id", "")
        )
        effect["step_status_after"] = after
        effect["protocol_closed"] = closed
        if after == effect["step_status_before"]:
            effect["note"] = (
                "L'étape liée n'a pas changé d'état — la synchronisation du "
                "modèle avale ses erreurs. Vérifiez le protocole dans "
                "l'application."
            )
    elif task.get("dossier_id"):
        effect["checked"] = True

    return _complete_task_payload(
        task, updated, new_status, current,
        already=False, effect=effect,
    )


_STATUS_STAMP = {
    "terminée": "Complétée",
    "annulée": "Annulée",
    "en_cours": "Mise en cours",
}


def _no_effect() -> dict:
    """The protocol_step_effect object, ALWAYS present.

    Every key is emitted unconditionally (the schema auto-requires them),
    and `checked` says whether the lookup even ran — so an absent cascade
    is never confused with an unexamined one.
    """
    return {
        "checked": False,
        "linked_step_found": False,
        "protocol_id": "",
        "step_id": "",
        "step_title": "",
        "step_status_before": "",
        "step_status_after": "",
        "protocol_closed": False,
        "note": "",
    }


def _complete_task_payload(
    original: dict,
    result: dict,
    new_status: str,
    previous: str,
    *,
    already: bool,
    effect: dict,
) -> dict:
    dossier = None
    dossier_id = result.get("dossier_id") or ""
    if dossier_id:
        dossier = dossier_model.get_dossier(dossier_id)
    # The SAME entity shape every creator emits (_written_entity's core),
    # not a full task row: one contract for every write result.
    entity = {
        "id": result.get("id", ""),
        "dossier_id": result.get("dossier_id") or "",
        "dossier_file_number": result.get("dossier_file_number", ""),
        "dossier_title": result.get("dossier_title", ""),
        "label": result.get("title", ""),
        "date": date_str(result.get("due_date")),
        "status": result.get("status", ""),
        "previous_status": previous,
        "completed_date": iso_mtl(_as_utc(result.get("completed_date"))),
        "is_overdue": _task_row(result).get("is_overdue", False),
    }
    payload = _entity_write_result(
        "task", entity, dossier=dossier, dav_exposed=True,
        # An unchanged task is not a write: no CTag, no cascade, replayable.
        wrote=not already,
        verb="completed", created=False,
    )
    payload["already_completed"] = already
    payload["protocol_step_effect"] = effect
    if already:
        payload["warnings"].append(
            f"La tâche portait déjà le statut « {new_status} » : rien n'a "
            "été modifié."
        )
    if effect.get("protocol_closed"):
        payload["warnings"].append(
            "C'était la dernière étape ouverte : le PROTOCOLE ENTIER est "
            "passé à « complété ». Ses étapes n'apparaîtront plus dans "
            "get_agenda. Si ce n'était pas voulu : reopen_task sur cette "
            "tâche rouvre l'étape et réactive le protocole (ou l'application)."
        )
    return payload


# ════════════════════════════════════════════════════════════════════════
# Lot 1b — the agenda edits: update_task, reopen_task, update_note,
# edit_analyse
# ════════════════════════════════════════════════════════════════════════
#
# Each REPLACES a stored value on a DAV-exposed record (tasks, notes), so
# each reports its CTag bump through _entity_write_result — which runs the
# full relocation (dav.sync.relocation_plan: tombstone old → bump old →
# un-tombstone new → bump new) when the record MOVED to another dossier.
#
# The shared discipline, in this order:
# * ids resolve first — an unknown task, note or dossier is refused, never
#   downgraded (a note filed under « Général » because its dossier id did
#   not resolve is the silent loss create_note already refuses);
# * the model payload is built key by key, never `**args`;
# * a call whose every value is ALREADY stored writes NOTHING — no model
#   call, no etag churn, no CTag bump — and says so (`changed_fields: []`).
#   It is decided before the etag check: a request that changes nothing
#   needs no current version (the set_step_status rule), and it is what
#   makes a replay without an idempotency_key harmless;
# * otherwise the etag the caller names must still be the stored one, and
#   when it names none the handler compare-and-sets on its OWN read
#   (_expected_etag) — every payload here was computed from that read;
# * refusals name the field and never quote content (the span rule).

_TASK_SUBJECT = "Cette tâche a été modifiée"
_NOTE_SUBJECT = "Cette note a été modifiée"
_ANALYSE_SUBJECT = "La théorie de la cause a été modifiée"

_TASK_EDIT_KEYS = (
    "title", "description", "priority", "category", "due_date",
    "phase", "sous_phase", "dossier_id",
)
_NOTE_EDIT_KEYS = ("title", "category", "pinned", "content", "dossier_id")

# The dated provenance lines a REPLACEMENT opens with (plan rule 5 keeps the
# stored `updated_via`; these say it in the text the lawyer reads). Kept as
# (prefix, suffix) pairs so a body read back and re-sent — stamp included —
# is recognised and the stamp REPLACED rather than stacked.
_NOTE_REVISION_STAMP = (
    "*Révisée par Claude le ", " — version précédente conservée*",
)
_BLOC_REVISION_STAMP = (
    "*Bloc révisé par Claude le ", " — version précédente conservée*",
)
_ANALYSE_REWRITE_STAMP = (
    "*Théorie révisée par Claude le ", " — version précédente conservée*",
)
# A stamp line is short; a longer first line that happens to start and end
# like one is the lawyer's text, and is never removed.
_STAMP_LINE_MAX = 160


def _stamp_line(kind: tuple[str, str], day: date) -> str:
    return f"{kind[0]}{format_date_fr(day)}{kind[1]}"


def _without_leading_stamp(text: str, kind: tuple[str, str]) -> str:
    """*text* minus a first line that is an earlier stamp of *kind*.

    So a body read back with get_note and sent again does not pile the
    stamps up at its top. Linear — one partition, no regular expression
    (the CWE-1333 doctrine of utils/analyse_blocs). Anything that is not
    exactly a stamp line is left alone."""
    body = text.lstrip("\r\n")
    first, _sep, rest = body.partition("\n")
    line = first.rstrip("\r").strip()
    prefix, suffix = kind
    if (len(line) <= _STAMP_LINE_MAX and line.startswith(prefix)
            and line.endswith(suffix)):
        return rest.lstrip("\r\n")
    return text


def _dossier_for(dossier_id: Optional[str]) -> Optional[dict]:
    """The dossier a DAV-exposed record lives in, for the closed-dossier
    warning: « Général » when none; ``None`` when the read failed —
    _entity_write_result then claims nothing about visibility."""
    if not dossier_id:
        return _general_scope()
    return dossier_model.get_dossier(dossier_id)


def _refuse_outside_vocabulary(args: dict, key: str, allowed) -> None:
    """The model's vocabulary guard, repeated so the refusal names the
    field — and made stricter: the model lets ``""`` through (« no value »),
    which on an EDIT would erase the stored one."""
    if key in args and args.get(key) not in allowed:
        raise ToolArgumentError(
            f"« {key} » : valeur hors vocabulaire. Valeurs admises : "
            + ", ".join(allowed) + ". Rien n'a été modifié."
        )


def _read_task(task_id: str) -> dict:
    """The task an edit is about — « introuvable » only when the store SAID
    so. ``get_task`` answers ``None`` on a read error too, and « Tâche
    introuvable » about a task that exists would send the caller hunting
    for an id that was right all along."""
    try:
        task = task_model.get_task_strict(task_id)
    except Exception:
        raise ToolArgumentError(
            "Lecture de la tâche impossible — réessayez. Rien n'a été "
            "modifié."
        )
    if not task:
        raise ToolArgumentError(
            f"Tâche introuvable : {task_id}. Vérifiez l'identifiant avec "
            "list_tasks — rien n'a été modifié."
        )
    return task


def _read_note(note_id: str) -> dict:
    """The note an edit is about — the :func:`_read_task` rule."""
    try:
        note = note_model.get_note_strict(note_id)
    except Exception:
        raise ToolArgumentError(
            "Lecture de la note impossible — réessayez. Rien n'a été "
            "modifié."
        )
    if note is None:
        raise ToolArgumentError(
            f"Note introuvable : {note_id}. Utilisez list_notes pour obtenir "
            "un note_id valide. Rien n'a été modifié."
        )
    return note


def _resolve_move(dossier_id: str) -> tuple[str, dict]:
    """The target of a MOVE: ``""`` = « Général », anything else must
    resolve (refused, never downgraded)."""
    return _resolve_write_dossier({"dossier_id": dossier_id}, required=False)


# ── update_task (WRITE) ─────────────────────────────────────────────────

def _task_edit_entity(doc: dict) -> dict:
    return {
        "id": doc.get("id", ""),
        "dossier_id": doc.get("dossier_id") or "",
        "dossier_file_number": doc.get("dossier_file_number", ""),
        "dossier_title": doc.get("dossier_title", ""),
        "label": doc.get("title", ""),
        "date": date_str(doc.get("due_date")),
        "status": doc.get("status", ""),
        "priority": doc.get("priority", ""),
        "category": doc.get("category", ""),
        "phase": doc.get("phase", "") or "",
        "sous_phase": doc.get("sous_phase", "") or "",
        # The record AS STORED after this call — the next edit's etag.
        "etag": concurrency.etag_of(doc),
    }


def _task_changed_fields(existing: dict, data: dict) -> list[str]:
    changed = []
    for key, value in data.items():
        before = existing.get(key)
        if key == "due_date":
            if date_str(before) != date_str(value):
                changed.append(key)
        elif (before or "") != (value or ""):
            changed.append(key)
    return changed


def update_task(args: dict) -> dict:
    return run_write("update_task", args, lambda: _update_task_impl(args))


def _update_task_impl(args: dict) -> dict:
    task_id = (args.get("task_id") or "").strip()
    if not task_id:
        raise ToolArgumentError("`task_id` est requis.")
    existing = _read_task(task_id)
    if not any(key in args for key in _TASK_EDIT_KEYS):
        raise ToolArgumentError(
            "Aucun champ à modifier : nommez au moins title, description, "
            "priority, category, due_date, phase, sous_phase ou dossier_id. "
            "Le statut se change avec complete_task ou reopen_task."
        )
    _refuse_outside_vocabulary(args, "priority", task_model.VALID_PRIORITIES)
    _refuse_outside_vocabulary(args, "category", task_model.VALID_CATEGORIES)

    # EXPLICIT whitelist, presence-based: an absent key is left alone, a
    # present one replaces. Never `status` — the non-toggle status tools
    # own it (complete_task / reopen_task), and the schema refuses it.
    data: dict[str, Any] = {}
    if "title" in args:
        title = _clean_entity_text(args.get("title") or "", "title")
        if not title:
            raise ToolArgumentError("« title » ne peut pas être vide.")
        data["title"] = title
    if "description" in args:
        data["description"] = _clean_entity_text(
            args.get("description") or "", "description")
    for key in ("priority", "category"):
        if key in args:
            data[key] = args[key]
    if "due_date" in args:
        data["due_date"] = _write_date(args, "due_date", required=False)
    pair = _optional_phase_pair(args)
    if pair is not None:
        data["phase"], data["sous_phase"] = pair

    old_dossier = existing.get("dossier_id") or ""
    new_dossier = (
        (args.get("dossier_id") or "").strip() if "dossier_id" in args
        else old_dossier
    )
    moved = new_dossier != old_dossier
    changed = _task_changed_fields(existing, data)
    if moved:
        changed.append("dossier_id")
    if not changed:
        return _task_edit_payload(
            existing, dossier=_dossier_for(old_dossier), changed=[],
            moved=False, old_dossier=old_dossier, wrote=False,
        )

    expected = _expected_etag(
        args, existing, tool="update_task", subject=_TASK_SUBJECT)
    target: Optional[dict] = None
    if moved:
        new_dossier, target = _resolve_move(new_dossier)
        # Tasks store None for « Général » (notes store ""): the model's
        # convention, which collection_for reads either way. The labels are
        # re-snapshotted from the TARGET — what the phone and the Outlook
        # mirror print.
        data["dossier_id"] = new_dossier or None
        data["dossier_file_number"] = target.get("file_number", "")
        data["dossier_title"] = target.get("title", "")

    # The model re-validates the WHOLE merged document: a legacy task with
    # an out-of-vocabulary value fails for a reason invisible in the app.
    # Said here, naming it, before any write.
    errors = task_model._validate({**existing, **data})
    if errors:
        raise ToolArgumentError("; ".join(errors))

    updated, errors = task_model.update_task(
        task_id, data, expected_etag=expected)
    _raise_if_stale(
        errors, tool="update_task", subject=_TASK_SUBJECT,
        reread=lambda: task_model.get_task(task_id),
    )
    if errors:
        # The step-link rule lives in the MODEL (lot 1a): a task a protocol
        # step links never changes dossier. Its words, naming the field.
        if moved and any(e in (task_model.STEP_LINKED_MOVE_REFUSED,
                               task_model.STEP_LINK_CHECK_FAILED)
                         for e in errors):
            raise ToolArgumentError("`dossier_id` refusé : " + " ".join(errors))
        raise ToolArgumentError("; ".join(errors))

    payload = _task_edit_payload(
        updated, dossier=target if moved else _dossier_for(old_dossier),
        changed=changed, moved=moved, old_dossier=old_dossier, wrote=True,
    )
    related = existing.get("related_note_id")
    if moved and related:
        note = note_model.get_note(related)
        if note is not None and (note.get("dossier_id") or "") != new_dossier:
            payload["warnings"].append(
                "Cette tâche reste liée à une note d'un autre dossier : sur "
                "le téléphone, jtx Board ne montre ce lien parent qu'entre "
                "deux éléments d'une même collection."
            )
    if "due_date" in changed:
        try:
            linked = protocol_model.find_step_for_task(
                task_id, updated.get("dossier_id"))
        except Exception:
            linked = None
        if linked is not None:
            payload["warnings"].append(
                "Cette tâche est liée à une étape de protocole : l'échéance "
                "de l'étape, elle, ne change pas."
            )
    return payload


def _task_edit_payload(
    doc: dict, *, dossier: Optional[dict], changed: list[str], moved: bool,
    old_dossier: str, wrote: bool,
) -> dict:
    payload = _entity_write_result(
        "task", _task_edit_entity(doc), dossier=dossier, dav_exposed=True,
        verb="updated", created=False, wrote=wrote,
        previous_dossier_id=old_dossier,
    )
    payload["changed_fields"] = changed
    payload["moved"] = moved
    if not wrote:
        payload["warnings"].append(
            "Toutes les valeurs envoyées étaient déjà enregistrées : rien "
            "n'a été modifié."
        )
    return payload


# ── reopen_task (WRITE) ─────────────────────────────────────────────────

_REOPEN_TARGETS = ("à_faire", "en_cours")


def _reopen_no_effect() -> dict:
    """The protocol_step_effect object, ALWAYS complete (the schema
    requires every key); ``checked`` says whether a lookup even ran."""
    return {
        "checked": False,
        "linked_step_found": False,
        "protocol_id": "",
        "step_id": "",
        "step_title": "",
        "step_status_before": "",
        "step_status_after": "",
        "protocol_status_before": "",
        "protocol_status_after": "",
        "protocol_reopened": False,
        "note": "",
    }


def _reread_step_state(
    protocol_id: str, step_id: str
) -> Optional[tuple[str, str]]:
    """``(step_status, protocol_status)`` re-read AFTER the write, or
    ``None`` when that re-read produced nothing to report.

    The cascade runs after the task commit and logs rather than raises, so
    a predicted outcome could be false; one keyed read reports what IS.
    ``get_protocol`` answers ``None`` on a read ERROR as well as on an
    absence, and a step it no longer lists has no status to report: both
    are ``None`` here, so the caller says « not re-read » instead of
    reporting an empty status — which a reader would take for « the
    protocol did not reopen »."""
    try:
        protocol = protocol_model.get_protocol(protocol_id)
    except Exception:
        return None
    if not protocol:
        return None
    step = next((s for s in protocol.get("steps", []) or []
                 if s.get("id") == step_id), None)
    if step is None:
        return None
    return step.get("status", ""), protocol.get("status", "")


def reopen_task(args: dict) -> dict:
    return run_write("reopen_task", args, lambda: _reopen_task_impl(args))


def _reopen_task_impl(args: dict) -> dict:
    task_id = (args.get("task_id") or "").strip()
    if not task_id:
        raise ToolArgumentError("`task_id` est requis.")
    target = args.get("status") or "à_faire"
    if target not in _REOPEN_TARGETS:
        raise ToolArgumentError(
            "`status` doit être « à_faire » ou « en_cours ». Pour clore une "
            "tâche, utilisez complete_task."
        )
    task = _read_task(task_id)
    current = task.get("status", "")

    # Already there: write NOTHING (no cascade, no CTag) — replayable.
    if current == target:
        return _reopen_payload(task, task, previous=current, already=True,
                               effect=_reopen_no_effect())
    if current == "à_faire":
        raise ToolArgumentError(
            "Cette tâche est déjà ouverte (« à_faire ») : pour la mettre "
            "« en_cours », utilisez complete_task avec status « en_cours ». "
            "Rien n'a été modifié."
        )
    if current not in ("terminée", "annulée", "en_cours"):
        raise ToolArgumentError(
            "Le statut enregistré de cette tâche est hors vocabulaire : "
            "corrigez-la dans l'application. Rien n'a été modifié."
        )
    # A cancellation is a DECISION: undoing it must be asked for in so many
    # words — never inferred from a reopen of « a task ».
    if current == "annulée" and args.get("reopen_cancelled") is not True:
        raise ToolArgumentError(
            "Cette tâche est « annulée » — une décision. La rouvrir exige "
            "`reopen_cancelled: true` : confirmez-le d'abord avec "
            "l'utilisateur. Rien n'a été modifié."
        )

    expected = _expected_etag(
        args, task, tool="reopen_task", subject=_TASK_SUBJECT)
    data = {"status": target}
    errors = task_model._validate({**task, **data})
    if errors:
        raise ToolArgumentError("; ".join(errors))

    # The before-state, for the report. The MODEL decides feasibility
    # (require_step_follow below) — this read only lets the payload say
    # what the cascade found and what it did.
    lookup_failed = False
    try:
        before = protocol_model.find_step_for_task(
            task_id, task.get("dossier_id"))
    except Exception:
        before, lookup_failed = None, True

    # require_step_follow: a linked « complété » step that cannot reopen
    # (protocol suspended, closed by hand, another protocol actif) refuses
    # the reopen BEFORE the task is written — never a task open beside a
    # completed step (plan catalogue, lot 1).
    updated, errors = task_model.update_task(
        task_id, data, expected_etag=expected, require_step_follow=True)
    _raise_if_stale(
        errors, tool="reopen_task", subject=_TASK_SUBJECT,
        reread=lambda: task_model.get_task(task_id),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))

    effect = _reopen_no_effect()
    if before is not None:
        protocol, step = before
        protocol_id = protocol.get("id", "")
        step_id = step.get("id", "")
        reread = _reread_step_state(protocol_id, step_id)
        step_after, protocol_after = reread if reread is not None else ("", "")
        effect.update({
            "checked": True,
            "linked_step_found": True,
            "protocol_id": protocol_id,
            "step_id": step_id,
            "step_title": step.get("title", ""),
            "step_status_before": step.get("status", ""),
            "step_status_after": step_after,
            "protocol_status_before": protocol.get("status", ""),
            "protocol_status_after": protocol_after,
            "protocol_reopened": (
                protocol.get("status", "") != "actif"
                and protocol_after == "actif"),
        })
        if reread is None:
            effect["note"] = (
                "La tâche est enregistrée, mais l'état de l'étape liée et de son "
                "protocole n'a pas pu être relu après l'écriture : "
                "step_status_after, protocol_status_after et "
                "protocol_reopened ne disent donc rien. Vérifiez le "
                "protocole dans l'application."
            )
        elif step.get("status") == "complété" and step_after == "complété":
            effect["note"] = (
                "L'étape liée est restée « complété » : sa synchronisation "
                "a échoué après l'écriture de la tâche. Vérifiez le "
                "protocole dans l'application."
            )
    elif lookup_failed:
        effect["note"] = (
            "La recherche de l'étape liée n'a pas pu être relue pour ce "
            "rapport : vérifiez le protocole dans l'application."
        )
    else:
        effect["checked"] = True

    return _reopen_payload(task, updated, previous=current, already=False,
                           effect=effect)


def _reopen_payload(
    original: dict, result: dict, *, previous: str, already: bool,
    effect: dict,
) -> dict:
    entity = {
        "id": result.get("id", ""),
        "dossier_id": result.get("dossier_id") or "",
        "dossier_file_number": result.get("dossier_file_number", ""),
        "dossier_title": result.get("dossier_title", ""),
        "label": result.get("title", ""),
        "date": date_str(result.get("due_date")),
        "status": result.get("status", ""),
        "previous_status": previous,
        "completed_date": iso_mtl(_as_utc(result.get("completed_date"))),
        "is_overdue": _task_row(result).get("is_overdue", False),
        "etag": concurrency.etag_of(result),
    }
    payload = _entity_write_result(
        "task", entity, dossier=_dossier_for(result.get("dossier_id")),
        dav_exposed=True, verb="reopened", created=False,
        wrote=not already,
    )
    payload["already_open"] = already
    payload["protocol_step_effect"] = effect
    if already:
        payload["warnings"].append(
            f"La tâche portait déjà le statut « {previous} » : rien n'a été "
            "modifié."
        )
    if effect.get("protocol_reopened"):
        payload["warnings"].append(
            "Le protocole que la clôture automatique avait refermé est de "
            "nouveau « actif » : ses échéances reparaissent dans get_agenda."
        )
    return payload


# ── update_note (WRITE) ─────────────────────────────────────────────────

def _note_edit_entity(doc: dict) -> dict:
    return {
        "id": doc.get("id", ""),
        "dossier_id": doc.get("dossier_id") or "",
        "dossier_file_number": doc.get("dossier_file_number", ""),
        "dossier_title": doc.get("dossier_title", ""),
        "label": doc.get("title", ""),
        "date": iso_mtl(_as_utc(doc.get("created_at"))),
        "category": doc.get("category", ""),
        "pinned": bool(doc.get("pinned")),
        "content_length": len(doc.get("content", "") or ""),
        "etag": concurrency.etag_of(doc),
    }


def _note_changed_fields(existing: dict, data: dict) -> list[str]:
    changed = []
    for key, value in data.items():
        before = existing.get(key)
        if key == "pinned":
            if bool(before) != bool(value):
                changed.append(key)
        elif (before or "") != (value or ""):
            changed.append(key)
    return changed


def _tasks_left_behind(note_id: str, new_dossier: str) -> Optional[int]:
    """How many tasks linked to this note (RELATED-TO) stay out of its new
    collection; ``None`` when that could not be read — never a false 0."""
    try:
        linked = task_model.list_tasks_for_note(note_id)
    except Exception:
        from utils.logging_setup import log_unexpected

        log_unexpected("mcp update_note: linked task count failed",
                       note_id=note_id)
        return None
    return sum(1 for t in linked
               if (t.get("dossier_id") or "") != (new_dossier or ""))


def update_note(args: dict) -> dict:
    return run_write("update_note", args, lambda: _update_note_impl(args))


def _update_note_impl(args: dict) -> dict:
    note_id = (args.get("note_id") or "").strip()
    if not note_id:
        raise ToolArgumentError("`note_id` est requis.")
    existing = _read_note(note_id)
    # The théorie de la cause has its own tool, which keeps its eight
    # headings; replaced wholesale here it could lose them. It also never
    # moves (the MODEL refuses that on every path since lot 1a).
    if existing.get("is_analyse"):
        raise ToolArgumentError(
            "Cette note est la théorie de la cause du dossier : elle se "
            "modifie avec edit_analyse (bloc par bloc ou en entier) et ne "
            "change jamais de dossier. Rien n'a été modifié."
        )
    if not any(key in args for key in _NOTE_EDIT_KEYS):
        raise ToolArgumentError(
            "Aucun champ à modifier : nommez au moins title, category, "
            "pinned, content ou dossier_id."
        )
    # D8: replacing prose demands the version it replaces — the revision
    # snapshot is taken against it, in the same transaction.
    if "content" in args and "expected_etag" not in args:
        raise ToolArgumentError(
            "`expected_etag` est requis pour remplacer le contenu d'une "
            "note : relisez-la avec get_note (ou list_notes) et renvoyez son "
            "etag. Rien n'a été modifié."
        )
    _refuse_outside_vocabulary(args, "category", note_model.VALID_CATEGORIES)

    data: dict[str, Any] = {}
    if "title" in args:
        title = _clean_note_text((args.get("title") or "").strip(), "title")
        if not title:
            raise ToolArgumentError("« title » ne peut pas être vide.")
        data["title"] = title
    if "category" in args:
        data["category"] = args["category"]
    if "pinned" in args:
        data["pinned"] = bool(args.get("pinned"))
    if "content" in args:
        body = _clean_note_text((args.get("content") or "").strip(), "content")
        body = _without_leading_stamp(body, _NOTE_REVISION_STAMP).strip()
        if not body:
            raise ToolArgumentError(
                "« content » ne peut pas être vide (la mention de révision "
                "seule ne fait pas une note)."
            )
        content = f"{_stamp_line(_NOTE_REVISION_STAMP, _today_mtl())}\n\n{body}"
        # Length FIRST — sanitize also truncates, so an over-long body would
        # otherwise trip the chevron check below and report the wrong reason.
        if len(content) > note_model.CONTENT_MAX_LENGTH:
            raise ToolArgumentError(
                f"Le contenu assemblé ({len(content)} caractères, mention de "
                f"révision comprise) dépasse le plafond de "
                f"{note_model.CONTENT_MAX_LENGTH} : raccourcissez-le. Rien "
                "n'a été modifié."
            )
        # Post-condition on the EXACT string stored (the join rule).
        if not _survives_storage(content, note_model.CONTENT_MAX_LENGTH):
            raise ToolArgumentError(
                "Le contenu assemblé ne peut pas être enregistré intact. "
                + _CHEVRON_ADVICE
            )
        data["content"] = content

    old_dossier = existing.get("dossier_id") or ""
    new_dossier = (
        (args.get("dossier_id") or "").strip() if "dossier_id" in args
        else old_dossier
    )
    moved = new_dossier != old_dossier
    changed = _note_changed_fields(existing, data)
    if moved:
        changed.append("dossier_id")
    if not changed:
        payload = _note_edit_payload(
            existing, dossier=_dossier_for(old_dossier), changed=[],
            moved=False, old_dossier=old_dossier, wrote=False,
            revision_id=None, left_behind=0,
        )
        return payload

    expected = _expected_etag(
        args, existing, tool="update_note", subject=_NOTE_SUBJECT)
    target: Optional[dict] = None
    if moved:
        new_dossier, target = _resolve_move(new_dossier)
        data["dossier_id"] = new_dossier
        data["dossier_file_number"] = target.get("file_number", "")
        data["dossier_title"] = target.get("title", "")

    note, errors = note_model.update_note(
        note_id, data, expected_etag=expected,
        revision="content" if "content" in changed else None,
    )
    _raise_if_stale(
        errors, tool="update_note", subject=_NOTE_SUBJECT,
        reread=lambda: note_model.get_note(note_id),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))

    left = _tasks_left_behind(note_id, new_dossier) if moved else 0
    return _note_edit_payload(
        note, dossier=target if moved else _dossier_for(old_dossier),
        changed=changed, moved=moved, old_dossier=old_dossier, wrote=True,
        revision_id=note.get("_revision_id") or None, left_behind=left,
    )


def _note_edit_payload(
    doc: dict, *, dossier: Optional[dict], changed: list[str], moved: bool,
    old_dossier: str, wrote: bool, revision_id: Optional[str],
    left_behind: Optional[int],
) -> dict:
    payload = _entity_write_result(
        "note", _note_edit_entity(doc), dossier=dossier, dav_exposed=True,
        verb="updated", created=False, wrote=wrote,
        previous_dossier_id=old_dossier,
    )
    payload["changed_fields"] = changed
    payload["moved"] = moved
    payload["revision_id"] = revision_id
    payload["linked_tasks_left_behind"] = left_behind
    if not wrote:
        payload["warnings"].append(
            "Toutes les valeurs envoyées étaient déjà enregistrées : rien "
            "n'a été modifié."
        )
    if left_behind is None:
        payload["warnings"].append(
            "Les tâches liées à cette note n'ont pas pu être comptées : "
            "vérifiez-les dans l'application."
        )
    elif left_behind:
        payload["warnings"].append(
            f"{left_behind} tâche(s) liée(s) à cette note reste(nt) dans "
            "leur dossier : sur le téléphone, jtx Board n'affiche plus ce "
            "lien parent."
        )
    return payload


# ── edit_analyse (WRITE) ────────────────────────────────────────────────

def _analyse_operations_text(
    current: str, operations: Any, day: date,
) -> tuple[str, list[dict], str]:
    """``(new content, blocs_changed, revision field)`` of an operation list.

    The locator is ``utils/analyse_blocs`` — it refuses rather than
    guesses, and re-parses its own result (every zone but the target
    byte-identical). A replaced bloc opens with a dated revision line; an
    appended block gets the « Ajouté par Claude » line — never a ``---``,
    which inside a bloc would read as a bloc boundary."""
    if (not isinstance(operations, list)
            or not 1 <= len(operations) <= ANALYSE_OPERATIONS_MAX):
        raise ToolArgumentError(
            f"`operations` : de 1 à {ANALYSE_OPERATIONS_MAX} opérations. "
            "Rien n'a été modifié."
        )
    ops: list[dict] = []
    changed: list[dict] = []
    for index, op in enumerate(operations):
        if not isinstance(op, dict):
            raise ToolArgumentError(
                f"`operations[{index}]` doit être un objet {{bloc, mode, "
                "content}. Rien n'a été modifié.")
        bloc, mode, text = op.get("bloc"), op.get("mode"), op.get("content")
        if bloc not in analyse_blocs.ZONE_KEYS:
            raise ToolArgumentError(
                f"`operations[{index}].bloc` : « entete » ou une lettre de A "
                "à H. Rien n'a été modifié.")
        if mode not in analyse_blocs.MODES:
            raise ToolArgumentError(
                f"`operations[{index}].mode` : « replace » ou « append ». "
                "Rien n'a été modifié.")
        if not isinstance(text, str) or len(text) > CONTENT_MAX_CHARS:
            raise ToolArgumentError(
                f"`operations[{index}].content` : du texte, au plus "
                f"{CONTENT_MAX_CHARS} caractères. Rien n'a été modifié.")
        text = _normalize_markdown(text)
        if not _survives_storage(text, note_model.CONTENT_MAX_LENGTH):
            raise ToolArgumentError(
                f"`operations[{index}].content` (bloc {bloc}) contient du "
                "texte entre chevrons qui serait supprimé à "
                f"l'enregistrement. {_CHEVRON_ADVICE}")
        if mode == "replace":
            body = _without_leading_stamp(text, _BLOC_REVISION_STAMP)
            stamp = _stamp_line(_BLOC_REVISION_STAMP, day)
            text = f"{stamp}\n\n{body}" if body.strip() else stamp
        ops.append({"bloc": bloc, "mode": mode, "content": text})
        changed.append({"bloc": bloc, "mode": mode,
                        "chars": len(op.get("content") or "")})
    try:
        new = analyse_blocs.apply_operations(
            current, ops,
            stamp=f"*Ajouté par Claude le {format_date_fr(day)}*",
        )
    except analyse_blocs.BlocStructureError as exc:
        raise ToolArgumentError(f"{exc.message} Rien n'a été modifié.")
    field = f"bloc:{ops[0]['bloc']}" if len(ops) == 1 else "content"
    return new, changed, field


def _analyse_rewrite_text(full: Any, day: date) -> str:
    """The whole new théorie, validated, with its dated revision line placed
    right after the level-one title (the start of the entête's body)."""
    if not isinstance(full, str) or not full.strip():
        raise ToolArgumentError("« full » ne peut pas être vide.")
    text = _normalize_markdown(full)
    if len(text) > note_model.CONTENT_MAX_LENGTH:
        raise ToolArgumentError(
            f"« full » dépasse le plafond de {note_model.CONTENT_MAX_LENGTH} "
            "caractères. Rien n'a été modifié.")
    if not _survives_storage(text, note_model.CONTENT_MAX_LENGTH):
        raise ToolArgumentError(
            "« full » contient du texte entre chevrons qui serait supprimé à "
            f"l'enregistrement. {_CHEVRON_ADVICE}")
    try:
        parsed = analyse_blocs.validate_full_rewrite(text)
    except analyse_blocs.BlocStructureError as exc:
        raise ToolArgumentError(f"{exc.message} Rien n'a été modifié.")
    at = parsed.entete.body_start
    head = text[:at]
    rest = _without_leading_stamp(text[at:], _ANALYSE_REWRITE_STAMP)
    rest = rest.lstrip("\r\n")
    if head and not head.endswith(("\n", "\r")):
        head += "\n"
    stamp = _stamp_line(_ANALYSE_REWRITE_STAMP, day)
    new = f"{head}\n{stamp}\n\n{rest}" if head else f"{stamp}\n\n{rest}"
    try:
        analyse_blocs.validate_full_rewrite(new)
    except analyse_blocs.BlocStructureError as exc:
        raise ToolArgumentError(f"{exc.message} Rien n'a été modifié.")
    return new


def edit_analyse(args: dict) -> dict:
    return run_write("edit_analyse", args, lambda: _edit_analyse_impl(args))


def _edit_analyse_impl(args: dict) -> dict:
    dossier_id, dossier = _resolve_write_dossier(args, required=True)
    operations = args.get("operations")
    full = args.get("full")
    if operations is not None and full is not None:
        raise ToolArgumentError(
            "Donnez `operations` ou `full`, jamais les deux. Rien n'a été "
            "modifié."
        )

    # No operation: the idempotent init. ensure_analyse_note fails CLOSED
    # (a read error or a duplicate writes nothing) and says whether THIS
    # call created the note — the only case that bumps a CTag.
    if operations is None and full is None:
        note, errors, created = note_model.ensure_analyse_note(dossier_id)
        if errors:
            raise ToolArgumentError("; ".join(errors))
        return _analyse_payload(
            note, dossier, mode="created" if created else "found",
            wrote=created, created=created, blocs_changed=[],
            revision_id=None,
        )

    if "expected_etag" not in args:
        raise ToolArgumentError(
            "`expected_etag` est requis pour modifier la théorie de la "
            "cause : relisez-la avec get_note (son id est analyse_note_id "
            "de get_dossier), ou appelez edit_analyse sans operations ni "
            "full pour obtenir son etag. Rien n'a été modifié."
        )
    try:
        note = note_model.find_analyse_note_strict(dossier_id)
    except note_model.AnalyseDuplicateError:
        raise ToolArgumentError(note_model.ANALYSE_DUPLICATE_ERROR)
    except note_model.AnalyseLookupError:
        raise ToolArgumentError(
            "Impossible de lire la théorie de la cause de ce dossier — "
            "réessayez. Rien n'a été modifié."
        )
    if note is None:
        raise ToolArgumentError(
            "Ce dossier n'a pas encore de théorie de la cause : appelez "
            "edit_analyse sans operations ni full pour la créer, puis "
            "modifiez-la avec l'etag rendu. Rien n'a été modifié."
        )
    # The version first: every locator below works on the text this etag
    # names, and an operation aimed from an older read must be re-aimed.
    expected = _expected_etag(
        args, note, tool="edit_analyse", subject=_ANALYSE_SUBJECT)

    current = note.get("content", "") or ""
    day = _today_mtl()
    if operations is not None:
        new, changed, field = _analyse_operations_text(current, operations, day)
        mode = "blocs"
    else:
        new, changed, field = _analyse_rewrite_text(full, day), [], "content:rewrite"
        mode = "full"

    if new == current:
        return _analyse_payload(
            note, dossier, mode="unchanged", wrote=False, created=False,
            blocs_changed=[], revision_id=None,
        )
    # Length FIRST (sanitize truncates), then the post-condition on the
    # exact string stored — the join of an insertion with its neighbours.
    if len(new) > note_model.CONTENT_MAX_LENGTH:
        raise ToolArgumentError(
            f"La théorie de la cause atteindrait {len(new)} caractères, au-"
            f"delà du plafond de {note_model.CONTENT_MAX_LENGTH}. Rien n'a "
            "été modifié."
        )
    if not _survives_storage(new, note_model.CONTENT_MAX_LENGTH):
        raise ToolArgumentError(
            "Combinés, le texte existant et le vôtre contiennent une paire de "
            "chevrons qui ferait disparaître du contenu à l'enregistrement. "
            + _CHEVRON_ADVICE
        )

    # Payload whitelist of ONE key: title, category, is_analyse, dateless
    # and dossier_id are never touched here. The revision snapshot of the
    # WHOLE replaced text commits in the same transaction (plan rule 4).
    updated, errors = note_model.update_note(
        note.get("id", ""), {"content": new}, expected_etag=expected,
        revision=field,
    )
    _raise_if_stale(
        errors, tool="edit_analyse", subject=_ANALYSE_SUBJECT,
        reread=lambda: note_model.get_note(note.get("id", "")),
    )
    if errors:
        raise ToolArgumentError("; ".join(errors))
    return _analyse_payload(
        updated, dossier, mode=mode, wrote=True, created=False,
        blocs_changed=changed,
        revision_id=updated.get("_revision_id") or None,
    )


def _analyse_payload(
    note: dict, dossier: Optional[dict], *, mode: str, wrote: bool,
    created: bool, blocs_changed: list[dict], revision_id: Optional[str],
) -> dict:
    content = note.get("content", "") or ""
    entity = {
        "id": note.get("id", ""),
        "dossier_id": note.get("dossier_id") or "",
        "dossier_file_number": note.get("dossier_file_number", ""),
        "dossier_title": note.get("dossier_title", ""),
        "label": note.get("title", ""),
        # A dateless jtx *Note*: it has no operative date.
        "date": None,
        "content_length": len(content),
        "etag": concurrency.etag_of(note),
    }
    payload = _entity_write_result(
        "note", entity, dossier=dossier, dav_exposed=True, verb="edited",
        created=created, wrote=wrote,
    )
    structure = _analyse_structure(content, headings=False)
    payload["mode"] = mode
    payload["structure"] = structure
    payload["blocs_changed"] = blocs_changed
    payload["revision_id"] = revision_id
    if mode == "unchanged":
        payload["warnings"].append(
            "Les opérations ne changeaient rien au texte : rien n'a été "
            "modifié."
        )
    if not structure["editable"]:
        payload["warnings"].append(
            "La théorie de la cause n'a pas ses huit titres « ## Bloc A » à "
            "« ## Bloc H » une fois chacun : toute opération par bloc sera "
            "refusée. Rétablissez-les, ou réécrivez-la en entier avec "
            "`full`."
        )
    return payload


# ════════════════════════════════════════════════════════════════════════
# Lot 1b (L6) — the protocols: create_protocol, update_protocol,
# add_protocol_step, update_protocol_step
# ════════════════════════════════════════════════════════════════════════
#
# Every write goes through services/protocoles.py (lot 1a, L2) — the door
# the web routes use too — so the rules are met where both paths meet
# them: the one-actif rule and the C.p.c. locks (model), the non-toggle
# step status and its cascade (model), the recompute that keeps completed
# steps and truly-confirmed CS dates (model), the linked-task alignment and
# its CTag bumps (service).
#
# A protocol and its steps are NOT DAV-exposed; the TASKS a protocol write
# creates or moves are. Those are the syncs reported here — `ctag_bumped`
# is about the linked tasks, and false when no task was written.
#
# L5's discipline, in this order: ids resolve first, STRICTLY (an
# unreadable protocol is never called missing); the model payload is built
# key by key; a call whose every value is already stored writes nothing and
# says so (decided before the etag check — a request that changes nothing
# needs no current version); the named etag must still be the stored one,
# else the handler compare-and-sets on its own read; the model guards are
# REPEATED so a refusal names its field; refusals never quote content.
# Results carry ids, dates, codes, counts and etags — never a step's notes
# or description (mcp_idempotency stores them 24 h).

_PROTOCOL_SUBJECT = "Ce protocole a été modifié"
_STEP_SUBJECT = "Cette étape a été modifiée"
_PROTOCOL_EDIT_KEYS = ("title", "notes", "court", "start_date", "status")
_STEP_FIELD_KEYS = (
    "deadline_date", "notes", "phase", "sous_phase", "title", "description",
    "cpc_reference",
)
# The C.p.c. text of a template (mandatory) step — the law's.
_STEP_LEGAL_KEYS = ("title", "description", "cpc_reference")
# A CS template date sent back as it stands stays a SUGGESTION — said, since
# « rien n'a été modifié » alone reads as « already confirmed ».
_SUGGESTION_KEPT = (
    "La date envoyée est celle que l'étape porte déjà : elle reste une "
    "SUGGESTION du gabarit CS, qu'un changement de la date de début "
    "déplacera. Le connecteur ne confirme qu'une date qu'il CHANGE ; la "
    "confirmer telle quelle se fait dans l'application (« Confirmer cette "
    "date »)."
)


def _read_protocol(protocol_id: str) -> dict:
    """The protocol (with its steps) an edit is about — « introuvable »
    only when the store SAID so (the _read_task rule)."""
    try:
        protocol = protocol_model.get_protocol_strict(protocol_id)
    except Exception:
        raise ToolArgumentError(
            "Lecture du protocole impossible — réessayez. Rien n'a été "
            "modifié."
        )
    if protocol is None:
        raise ToolArgumentError(
            f"Protocole introuvable : {protocol_id}. Utilisez "
            "list_protocol_steps pour obtenir un protocol_id valide. Rien "
            "n'a été modifié."
        )
    return protocol


def _protocol_step(protocol: dict, step_id: str) -> dict:
    step = next((s for s in protocol.get("steps") or []
                 if s.get("id") == step_id), None)
    if step is None:
        raise ToolArgumentError(
            f"Étape introuvable dans ce protocole : {step_id}. Utilisez "
            "list_protocol_steps pour obtenir un step_id valide. Rien n'a "
            "été modifié."
        )
    return step


def _inactive_protocol_refusal(protocol: dict) -> ToolArgumentError:
    """The connector's words for the model's ``protocole_non_actif``: the
    way out is a tool here, not the web form's button."""
    status = protocol.get("status", "")
    label = protocol_model.STATUS_LABELS.get(status, status).lower()
    return ToolArgumentError(
        f"Ce protocole est « {label} » : ses étapes ne se modifient pas "
        "tant qu'il n'est pas réactivé (update_protocol, status "
        "« actif »). Rien n'a été écrit."
    )


def _is_inactive_error(errors: list[str]) -> bool:
    """The model's « protocol not actif » refusals — of a step addition or
    field edit (every caller's rule since D17) or of a step status — in any
    status: the protocol may have closed between the handler's read and
    the transaction."""
    messages = set()
    for status in protocol_model.VALID_STATUSES:
        messages.add(protocol_model.inactive_protocol_edit_error(status))
        messages.add(protocol_model._inactive_protocol_error(status))
    return any(e in messages for e in errors)


def _bump_task_collection(dossier_id: Optional[str]) -> bool:
    """Bump the DAV collection a protocol's linked task lives in; return
    whether it succeeded. Guarded: the task write it announces has ALREADY
    committed (the note-writer rule — an exception escaping here would read
    as a retryable failure, and the retry would write twice)."""
    from utils.logging_setup import log_unexpected

    try:
        bump_ctag(collection_for(dossier_id))
        return True
    except Exception:
        log_unexpected("mcp protocol write: task CTag bump failed")
        return False


def _dav_visible(dossier_id: str) -> bool:
    """Whether the dossier's DAV collection is advertised to DavX5. A
    failed read claims nothing (visible) — the _write_result rule."""
    dossier = dossier_model.get_dossier(dossier_id) if dossier_id else None
    if dossier is None:
        return True
    return dossier.get("status", "") in ACTIVE_DOSSIER_STATUSES


def _step_brief(s: dict, today: date, protocol: dict) -> dict:
    """A step in a WRITE result: ids, dates, codes and the etag — never
    its notes or description."""
    deadline = _as_utc(s.get("deadline_date"))
    return {
        "id": s.get("id", ""),
        "order": s.get("order", 0),
        "title": s.get("title", ""),
        "deadline_date": date_str(deadline),
        "deadline_offset_days": s.get("deadline_offset_days"),
        "status": derive_step_status(s.get("status", ""), deadline,
                                     today=today),
        "mandatory": bool(s.get("mandatory")),
        "deadline_locked": bool(s.get("deadline_locked")),
        "date_is_suggestion": protocol_model.date_needs_confirmation(
            protocol, s),
        "linked_task_id": s.get("linked_task_id") or None,
        **_phase_pair(s),
        "etag": concurrency.etag_of(s),
    }


def _protocol_entity(p: dict) -> dict:
    return {
        "id": p.get("id", ""),
        "dossier_id": p.get("dossier_id") or "",
        "dossier_file_number": p.get("dossier_file_number", ""),
        "dossier_title": p.get("dossier_title", ""),
        "label": p.get("title", ""),
        "date": date_str(_as_utc(p.get("start_date"))),
        "protocol_type": p.get("protocol_type", ""),
        "status": p.get("status", ""),
        "end_date": date_str(_as_utc(p.get("end_date"))),
        "closed_by": p.get("closed_by") or "",
        # The protocol AS STORED after this call — the next edit's etag.
        "etag": concurrency.etag_of(p),
    }


def _step_entity(protocol: dict, s: dict) -> dict:
    return {
        "id": s.get("id", ""),
        "dossier_id": protocol.get("dossier_id") or "",
        "dossier_file_number": protocol.get("dossier_file_number", ""),
        "dossier_title": protocol.get("dossier_title", ""),
        "label": s.get("title", ""),
        "date": date_str(_as_utc(s.get("deadline_date"))),
        "protocol_id": protocol.get("id", ""),
        "status": s.get("status", ""),
        "mandatory": bool(s.get("mandatory")),
        # The step AS STORED after this call — update_protocol_step's
        # next expected_etag.
        "etag": concurrency.etag_of(s),
    }


def _date_valued_changes(before: dict, data: dict, date_keys) -> list[str]:
    """The keys of *data* whose value differs from *before* — dates
    compared as calendar days, strings with ``None`` read as ``""``."""
    changed = []
    for key, value in data.items():
        if key in date_keys:
            if date_str(_as_utc(before.get(key))) != date_str(value):
                changed.append(key)
        elif (before.get(key) or "") != (value or ""):
            changed.append(key)
    return changed


def _reread_protocol(protocol_id: str) -> Optional[dict]:
    """The protocol re-read AFTER a write, or ``None`` — best-effort: the
    write has committed, and a failed re-read is reported, never raised."""
    try:
        return protocol_model.get_protocol(protocol_id)
    except Exception:
        return None


# ── create_protocol (WRITE) ─────────────────────────────────────────────

def create_protocol(args: dict) -> dict:
    return run_write(
        "create_protocol", args, lambda: _create_protocol_impl(args))


def _create_protocol_impl(args: dict) -> dict:
    dossier_id, dossier = _resolve_write_dossier(args, required=True)
    ptype = args.get("protocol_type") or ""
    if ptype not in protocol_model.VALID_PROTOCOL_TYPES:
        raise ToolArgumentError(
            "« protocol_type » : valeur hors vocabulaire. Valeurs admises : "
            + ", ".join(protocol_model.VALID_PROTOCOL_TYPES)
            + ". Rien n'a été écrit."
        )
    start = _write_date(args, "start_date", required=True)
    title = ""
    if "title" in args:
        title = _clean_entity_text(args.get("title") or "", "title")
    notes = ""
    if "notes" in args:
        notes = _clean_entity_text(args.get("notes") or "", "notes")

    # The model's two refusals, repeated so each names its field and the
    # way out (the model re-decides both inside its transaction).
    if protocol_model.regime_mismatch(ptype, dossier):
        reasons = protocol_model._regime_errors(dossier_id, ptype) or [
            "Le régime du gabarit ne gouverne pas le tribunal de ce dossier."
        ]
        raise ToolArgumentError(
            "`protocol_type` refusé : " + " ".join(reasons)
            + " Rien n'a été écrit."
        )
    track = protocol_model.track_for_type(ptype)
    if ptype == "ouverture":
        existing_open = protocol_model.get_ouverture_protocol_for_dossier(dossier_id)
        if existing_open is not None:
            raise ToolArgumentError(
                "Ce dossier possède déjà un protocole d'ouverture "
                f"({existing_open.get('id', '')}). Rien n'a été écrit."
            )
    if ptype != "prejudiciaire":
        try:
            active = protocol_model._get_active_protocols_strict(
                dossier_id, track=track
            )
        except Exception:
            raise ToolArgumentError(protocol_model.ACTIVE_CHECK_FAILED)
        if active:
            raise ToolArgumentError(
                "Ce dossier a déjà un protocole actif "
                f"({active[0].get('id', '')}) sur cette piste : un seul "
                "peut l'être à la fois. Suspendez-le ou complétez-le "
                "d'abord (update_protocol, status), puis recommencez. Rien "
                "n'a été écrit."
            )

    make_tasks = args.get("create_linked_tasks") is True
    protocol, errors, report = protocol_service.create_protocol(
        dossier, ptype, start, title=title, notes=notes,
        create_linked_tasks=make_tasks,
    )
    if errors:
        if protocol_model.ONE_ACTIVE_ERROR in errors:
            raise ToolArgumentError(
                "`dossier_id` refusé : " + " ".join(errors))
        raise ToolArgumentError("; ".join(errors))

    bumped = False
    if report["tasks_created"]:
        bumped = _bump_task_collection(dossier_id)
    visible = (dossier or {}).get("status", "") in ACTIVE_DOSSIER_STATUSES
    today = deadlines.today_mtl()
    steps = sorted(protocol.get("steps") or [],
                   key=lambda s: s.get("order", 0))
    payload: dict[str, Any] = {
        "created": True,
        "entity_type": "protocol",
        "entity": _protocol_entity(protocol),
        "steps": [_step_brief(s, today, protocol) for s in steps],
        "tasks_created": report["tasks_created"],
        "tasks_linked": report["tasks_linked"],
        "tasks_failed": report["tasks_failed"],
        "ctag_bumped": bumped,
        "dav_synced": bumped and visible,
        "warnings": [],
    }
    warnings = payload["warnings"]
    if ptype == "cs_ordinaire":
        warnings.append(
            "Protocole CS : les dates des étapes sont des SUGGESTIONS "
            "(date_is_suggestion) tant qu'elles ne sont pas confirmées, et "
            "une suggestion suit la date de début si celle-ci change. Une "
            "date CHANGÉE avec update_protocol_step (deadline_date) est "
            "confirmée ; confirmer une suggestion telle quelle se fait dans "
            "l'application (« Confirmer cette date ») — le connecteur ne le "
            "fait pas."
        )
    if ptype == "prejudiciaire":
        warnings.append(
            "Protocole préjudiciaire créé en « brouillon » : ses rubriques "
            "proposées peuvent être ajustées, puis il s'active via "
            "update_protocol (status « actif »)."
        )
    if ptype == "conventionnel" and not steps:
        warnings.append(
            "Protocole conventionnel : il n'a aucune étape. Ajoutez-les "
            "avec add_protocol_step."
        )
    if report["tasks_failed"] or report["tasks_linked"] < report["tasks_created"]:
        warnings.append(
            "Le protocole est enregistré, mais certaines tâches liées n'ont "
            "pas pu être créées ou rattachées à leur étape "
            "(linked_task_id null) — vérifiez avec list_protocol_steps. Ne "
            "pas réessayer : le protocole existe."
        )
    if report["tasks_created"] and not bumped:
        warnings.append(
            "Les tâches liées sont enregistrées, mais la synchronisation "
            "DavX5 n'a pas pu être déclenchée : elles apparaîtront sur "
            "l'appareil au prochain changement dans ce dossier. Ne pas "
            "réessayer."
        )
    if report["tasks_created"] and not visible:
        warnings.append(
            f"Le dossier est « {(dossier or {}).get('status', '')} » : les "
            "tâches liées sont enregistrées et visibles dans l'application, "
            "mais les dossiers fermés ou archivés ne sont pas exposés à "
            "DavX5."
        )
    return payload


# ── update_protocol (WRITE) ─────────────────────────────────────────────

def update_protocol(args: dict) -> dict:
    return run_write(
        "update_protocol", args, lambda: _update_protocol_impl(args))


def _update_protocol_impl(args: dict) -> dict:
    protocol_id = (args.get("protocol_id") or "").strip()
    if not protocol_id:
        raise ToolArgumentError("`protocol_id` est requis.")
    existing = _read_protocol(protocol_id)
    if not any(key in args for key in _PROTOCOL_EDIT_KEYS):
        raise ToolArgumentError(
            "Aucun champ à modifier : nommez au moins title, notes, court, "
            "start_date ou status. Les étapes se modifient avec "
            "update_protocol_step."
        )
    _refuse_outside_vocabulary(args, "status", protocol_model.VALID_STATUSES)

    # EXPLICIT whitelist, presence-based.
    data: dict[str, Any] = {}
    if "title" in args:
        title = _clean_entity_text(args.get("title") or "", "title")
        if not title:
            raise ToolArgumentError("« title » ne peut pas être vide.")
        data["title"] = title
    for key in ("notes", "court"):
        if key in args:
            data[key] = _clean_entity_text(args.get(key) or "", key)
    if "start_date" in args:
        if not (args.get("start_date") or "").strip():
            raise ToolArgumentError(
                "« start_date » ne peut pas être vide : un protocole a "
                "toujours une date de début. Rien n'a été modifié."
            )
        data["start_date"] = _write_date(args, "start_date", required=True)
    if "status" in args:
        data["status"] = args["status"]

    changed = _date_valued_changes(existing, data, ("start_date",))
    previous_status = existing.get("status", "")
    if not changed:
        return _protocol_edit_payload(
            existing, previous_status=previous_status, changed=[],
            report=None)

    expected = _expected_etag(
        args, existing, tool="update_protocol", subject=_PROTOCOL_SUBJECT)
    new_status = data.get("status", previous_status)
    if "status" in changed and new_status == "actif":
        # The model re-decides in its transaction; this names the field.
        try:
            others = protocol_model._get_active_protocols_strict(
                existing.get("dossier_id") or "",
                exclude_id=protocol_id,
                track=protocol_model.track_of(existing),
            )
        except Exception:
            raise ToolArgumentError(
                "`status` refusé : " + protocol_model.ACTIVE_CHECK_FAILED)
        if others:
            raise ToolArgumentError(
                "`status` « actif » refusé : un autre protocole est actif "
                f"dans ce dossier ({others[0].get('id', '')}) — un seul "
                "peut l'être à la fois. Suspendez-le ou complétez-le "
                "d'abord. Rien n'a été écrit."
            )

    protocol, errors, report = protocol_service.update_protocol(
        protocol_id, {key: data[key] for key in changed},
        expected_etag=expected,
    )
    _raise_if_stale(
        errors, tool="update_protocol", subject=_PROTOCOL_SUBJECT,
        reread=lambda: protocol_model.get_protocol(protocol_id),
    )
    if errors:
        if any(e in (protocol_model.OTHER_ACTIVE_ON_REACTIVATION,
                     protocol_model.ACTIVE_CHECK_FAILED) for e in errors):
            raise ToolArgumentError("`status` refusé : " + " ".join(errors))
        raise ToolArgumentError("; ".join(errors))
    return _protocol_edit_payload(
        protocol, previous_status=previous_status, changed=changed,
        report=report)


def _protocol_edit_payload(
    protocol: dict, *, previous_status: str, changed: list[str],
    report: Optional[dict],
) -> dict:
    """``report`` is the service's, or ``None`` when nothing was written."""
    wrote = report is not None
    report = report or {}
    steps = {s.get("id"): s for s in protocol.get("steps") or []}
    tasks = {t["step_id"]: t for t in report.get("tasks", [])}
    moved = []
    for entry in report.get("moved_steps", []):
        step = steps.get(entry.get("step_id"), {})
        linked = entry.get("linked_task_id") or None
        moved.append({
            "step_id": entry.get("step_id", ""),
            "title": step.get("title", ""),
            "from": date_str(_as_utc(entry.get("old"))),
            "to": date_str(_as_utc(entry.get("new"))),
            "etag": concurrency.etag_of(step),
            "linked_task_id": linked,
            "task_outcome": (tasks.get(entry.get("step_id"), {}).get("outcome")
                             or "none") if linked else "none",
        })
    preserved = [
        {"step_id": e.get("step_id", ""),
         "title": steps.get(e.get("step_id"), {}).get("title", ""),
         "reason": e.get("reason", "")}
        for e in report.get("preserved_steps", [])
    ]
    counts = {key: int(report.get(key, 0) or 0)
              for key in protocol_service.ALIGN_OUTCOMES}
    aligned = [t for t in report.get("tasks", []) if t["outcome"] == "aligned"]
    bumped = bool(aligned) and all(t["ctag_bumped"] for t in aligned)
    visible = _dav_visible(protocol.get("dossier_id") or "") if aligned else True
    status = protocol.get("status", "")
    open_steps = sum(1 for s in steps.values() if s.get("status") != "complété")
    payload: dict[str, Any] = {
        "updated": True,
        "entity_type": "protocol",
        "entity": {**_protocol_entity(protocol),
                   "previous_status": previous_status},
        "changed_fields": changed,
        "recompute": {"moved": moved, "preserved": preserved},
        "linked_tasks": counts,
        "open_steps": open_steps,
        "ctag_bumped": bumped,
        "dav_synced": bumped and visible,
        "warnings": [],
    }
    warnings = payload["warnings"]
    if not wrote:
        warnings.append(
            "Toutes les valeurs envoyées étaient déjà enregistrées : rien "
            "n'a été modifié."
        )
        return payload
    if "status" in changed and status != "actif":
        warnings.append(
            f"Le protocole est maintenant « {status} » : ses étapes quittent "
            "get_agenda, et compléter ou rouvrir une tâche liée ne fait plus "
            "suivre son étape tant qu'il n'est pas réactivé."
        )
        if status == "complété" and open_steps:
            warnings.append(
                f"{open_steps} étape(s) restent ouvertes dans ce protocole "
                "complété."
            )
    if "status" in changed and status == "actif":
        warnings.append(
            "Le protocole est de nouveau actif : ses étapes reparaissent "
            "dans get_agenda."
        )
    if counts["diverged"]:
        warnings.append(
            f"{counts['diverged']} tâche(s) liée(s) gardent leur propre "
            "échéance, modifiée à la main : elles n'ont pas été déplacées."
        )
    if counts["failed"] or counts["missing"]:
        warnings.append(
            f"{counts['failed'] + counts['missing']} tâche(s) liée(s) n'ont "
            "pas pu être mises à jour (ou sont introuvables ou illisibles) — "
            "vérifiez-les avec list_tasks. Le protocole, lui, est enregistré."
        )
    if aligned and not bumped:
        warnings.append(
            "Les tâches liées déplacées sont enregistrées, mais la "
            "synchronisation DavX5 n'a pas pu être déclenchée : elles "
            "apparaîtront sur l'appareil au prochain changement dans ce "
            "dossier. Ne pas réessayer."
        )
    if aligned and bumped and not visible:
        warnings.append(
            "Le dossier est fermé ou archivé : les tâches liées déplacées "
            "sont enregistrées, mais n'apparaîtront pas sur le téléphone."
        )
    return payload


# ── add_protocol_step (WRITE) ───────────────────────────────────────────

def add_protocol_step(args: dict) -> dict:
    return run_write(
        "add_protocol_step", args, lambda: _add_protocol_step_impl(args))


def _add_protocol_step_impl(args: dict) -> dict:
    protocol_id = (args.get("protocol_id") or "").strip()
    if not protocol_id:
        raise ToolArgumentError("`protocol_id` est requis.")
    protocol = _read_protocol(protocol_id)
    if protocol.get("status", "") not in ("actif", "brouillon"):
        raise _inactive_protocol_refusal(protocol)
    title = _clean_entity_text(args.get("title") or "", "title")
    if not title:
        raise ToolArgumentError("« title » ne peut pas être vide.")
    data: dict[str, Any] = {"title": title}
    for key in ("description", "cpc_reference", "notes"):
        if key in args:
            data[key] = _clean_entity_text(args.get(key) or "", key)
    if "deadline_date" in args:
        data["deadline_date"] = _write_date(args, "deadline_date",
                                            required=False)
    phase, sous_phase = _resolve_phase_pair(args)
    if phase or sous_phase:
        data["phase"], data["sous_phase"] = phase, sous_phase

    make_task = args.get("create_linked_task") is True
    step, errors, report = protocol_service.add_step(
        protocol_id, data, create_linked_task=make_task)
    _raise_if_outcome_uncertain(errors, reread="list_protocol_steps")
    if errors:
        if _is_inactive_error(errors):
            raise _inactive_protocol_refusal(
                _reread_protocol(protocol_id) or protocol)
        raise ToolArgumentError("; ".join(errors))

    dossier_id = protocol.get("dossier_id") or ""
    bumped = _bump_task_collection(dossier_id) if report["task_created"] else False
    after = _reread_protocol(protocol_id)
    today = deadlines.today_mtl()
    payload: dict[str, Any] = {
        "created": True,
        "entity_type": "protocol_step",
        "entity": _step_entity(protocol, step),
        "step": _step_brief(step, today, protocol),
        "protocol_etag": concurrency.etag_of(after) if after else "",
        "linked_task_id": step.get("linked_task_id") or None,
        "task_created": bool(report["task_created"]),
        "ctag_bumped": bumped,
        "dav_synced": bumped and _dav_visible(dossier_id),
        "warnings": [],
    }
    warnings = payload["warnings"]
    if make_task and not report["task_created"]:
        warnings.append(
            "L'étape est enregistrée, mais sa tâche liée n'a pas pu être "
            "créée. Créez-la avec create_task si elle est nécessaire ; ne "
            "réessayez pas cet appel (il dédoublerait l'étape)."
        )
    elif report["task_created"] and not report["task_linked"]:
        warnings.append(
            "L'étape et une tâche sont enregistrées, mais le lien entre les "
            "deux n'a pas pu être posé : la tâche ne suivra pas l'étape. "
            "Ne pas réessayer."
        )
    if report["task_created"] and not bumped:
        warnings.append(
            "La tâche liée est enregistrée, mais la synchronisation DavX5 "
            "n'a pas pu être déclenchée : elle apparaîtra sur l'appareil au "
            "prochain changement dans ce dossier. Ne pas réessayer."
        )
    if after is None:
        warnings.append(
            "L'étape est enregistrée, mais le protocole n'a pas pu être relu "
            "pour en rendre l'etag (protocol_etag vide) : relisez-le avec "
            "list_protocol_steps avant de le modifier."
        )
    return payload


# ── update_protocol_step (WRITE) ────────────────────────────────────────

def update_protocol_step(args: dict) -> dict:
    return run_write(
        "update_protocol_step", args,
        lambda: _update_protocol_step_impl(args),
    )


def _no_status_change() -> dict:
    """The ``status_change`` object, ALWAYS complete (the schema requires
    every key); ``requested`` says whether the call asked for one."""
    return {
        "requested": False,
        "step_status_before": "",
        "step_status_after": "",
        "task_id": None,
        "task_status_before": "",
        "task_status_after": "",
        "task_sync": "none",
        "protocol_status_before": "",
        "protocol_status_after": "",
        "protocol_closed": False,
        "protocol_reopened": False,
        "note": "",
    }


def _no_linked_task(step: dict) -> dict:
    return {"task_id": step.get("linked_task_id") or None,
            "outcome": "none", "ctag_bumped": False}


def _update_protocol_step_impl(args: dict) -> dict:
    protocol_id = (args.get("protocol_id") or "").strip()
    step_id = (args.get("step_id") or "").strip()
    if not protocol_id or not step_id:
        raise ToolArgumentError("`protocol_id` et `step_id` sont requis.")
    protocol = _read_protocol(protocol_id)
    step = _protocol_step(protocol, step_id)
    fields = [key for key in _STEP_FIELD_KEYS if key in args]
    if not fields and "status" not in args:
        raise ToolArgumentError(
            "Aucun champ à modifier : nommez deadline_date, notes, phase, "
            "sous_phase, title, description, cpc_reference — ou status."
        )
    if fields and "status" in args:
        raise ToolArgumentError(
            "`status` ne se combine pas avec une modification de champs : "
            "ce seraient deux écritures distinctes, non atomiques. Modifiez "
            "d'abord les champs, puis le statut dans un second appel (avec "
            "l'etag rendu par le premier). Rien n'a été écrit."
        )
    if "status" in args:
        return _set_protocol_step_status(args, protocol, step)
    return _edit_protocol_step_fields(args, protocol, step)


def _edit_protocol_step_fields(args: dict, protocol: dict, step: dict) -> dict:
    protocol_id, step_id = protocol.get("id", ""), step.get("id", "")
    data: dict[str, Any] = {}
    for key in ("title", "description", "cpc_reference", "notes"):
        if key in args:
            value = _clean_entity_text(args.get(key) or "", key)
            if key == "title" and not value:
                raise ToolArgumentError("« title » ne peut pas être vide.")
            data[key] = value
    if "deadline_date" in args:
        data["deadline_date"] = _write_date(args, "deadline_date",
                                            required=False)
    pair = _optional_phase_pair(args)
    if pair is not None:
        data["phase"], data["sous_phase"] = pair

    # The model's C.p.c. locks, repeated so the refusal names the field.
    if step.get("mandatory"):
        for key in _STEP_LEGAL_KEYS:
            if key in data and (data[key] or "") != (step.get(key) or ""):
                raise ToolArgumentError(
                    f"`{key}` refusé : {protocol_model.LEGAL_TEXT_LOCKED}")
    if ("deadline_date" in data and date_str(data["deadline_date"])
            != date_str(_as_utc(step.get("deadline_date")))):
        if step.get("deadline_locked"):
            raise ToolArgumentError(
                f"`deadline_date` refusé : {protocol_model.DEADLINE_LOCKED} "
                "Rien n'a été enregistré.")
        if data["deadline_date"] is None and step.get("mandatory"):
            raise ToolArgumentError(
                "`deadline_date` refusé : "
                + protocol_model.MANDATORY_DEADLINE_REQUIRED)

    changed = _date_valued_changes(step, data, ("deadline_date",))
    # A CS suggestion sent back UNCHANGED is not confirmed: the model
    # confirms a date only when it changes (lot 1a — a notes save used to
    # « confirm » every date it re-posted), and the connector has no
    # confirmation flag. Silence here would let the caller believe the
    # date is now fixed, until a new start date moves it.
    kept_suggestion = (
        "deadline_date" in data and "deadline_date" not in changed
        and protocol_model.date_needs_confirmation(protocol, step)
    )
    if not changed:
        payload = _step_edit_payload(
            protocol, step, step, changed=[], date_confirmed_now=False,
            linked=_no_linked_task(step), status_change=_no_status_change(),
            wrote=False)
        if kept_suggestion:
            payload["warnings"].append(_SUGGESTION_KEPT)
        return payload
    expected = _expected_etag(
        args, step, tool="update_protocol_step", subject=_STEP_SUBJECT)
    if protocol.get("status", "") not in ("actif", "brouillon"):
        raise _inactive_protocol_refusal(protocol)

    result, errors, report = protocol_service.update_step(
        protocol_id, step_id, data, expected_etag=expected,
    )
    _raise_if_stale(
        errors, tool="update_protocol_step", subject=_STEP_SUBJECT,
        reread=lambda: _stored_step(protocol_id, step_id),
    )
    if errors:
        if _is_inactive_error(errors):
            raise _inactive_protocol_refusal(
                _reread_protocol(protocol_id) or protocol)
        legal = next((k for k in _STEP_LEGAL_KEYS if k in data), "title")
        named = {protocol_model.LEGAL_TEXT_LOCKED: legal,
                 protocol_model.DEADLINE_LOCKED: "deadline_date",
                 protocol_model.MANDATORY_DEADLINE_REQUIRED: "deadline_date"}
        field = next((named[e] for e in errors if e in named), None)
        prefix = f"`{field}` refusé : " if field else ""
        raise ToolArgumentError(prefix + "; ".join(errors))

    entry = next(iter(report.get("tasks") or []), None)
    linked = (
        {"task_id": entry["task_id"], "outcome": entry["outcome"],
         "ctag_bumped": entry["ctag_bumped"]}
        if entry else _no_linked_task(result)
    )
    # Only a CS template date is a suggestion a recompute would move; the
    # model stamps every changed deadline, and « confirmed » is news only
    # there.
    confirmed_at = result.get("date_confirmed_at")
    confirmed_now = (
        protocol.get("protocol_type") == "cs_ordinaire"
        and step.get("deadline_offset_days") is not None
        and bool(confirmed_at)
        and confirmed_at != step.get("date_confirmed_at")
    )
    payload = _step_edit_payload(
        protocol, step, result, changed=changed,
        date_confirmed_now=confirmed_now,
        linked=linked, status_change=_no_status_change(), wrote=True)
    if kept_suggestion:
        payload["warnings"].append(_SUGGESTION_KEPT)
    return payload


def _stored_step(protocol_id: str, step_id: str) -> Optional[dict]:
    protocol = protocol_model.get_protocol(protocol_id) or {}
    return next((s for s in protocol.get("steps") or []
                 if s.get("id") == step_id), None)


def _set_protocol_step_status(args: dict, protocol: dict, step: dict) -> dict:
    protocol_id, step_id = protocol.get("id", ""), step.get("id", "")
    target = args.get("status")
    if target not in protocol_model.STEP_STATUS_TARGETS:
        raise ToolArgumentError(
            "« status » : « complété » ou « à_venir » seulement. Rien n'a "
            "été modifié.")
    before = step.get("status", "")
    # The state it already has writes nothing — no etag needed, no open
    # protocol needed, no cascade (the model's own non-toggle rule).
    if protocol_model._step_already_at(before, target):
        unchanged = {
            **_no_status_change(),
            "requested": True,
            "step_status_before": before,
            "step_status_after": before,
            "task_id": step.get("linked_task_id") or None,
            "protocol_status_before": protocol.get("status", ""),
            "protocol_status_after": protocol.get("status", ""),
            "note": (
                "Rien n'a été écrit : l'étape était déjà dans l'état "
                "demandé (la tâche liée n'a pas été relue)."),
        }
        return _step_edit_payload(
            protocol, step, step, changed=[], date_confirmed_now=False,
            linked=_no_linked_task(step), status_change=unchanged,
            wrote=False, already=target)
    expected = _expected_etag(
        args, step, tool="update_protocol_step", subject=_STEP_SUBJECT)

    # The model's gate, repeated so the refusal names the way out. The
    # model re-decides in its transaction and stays the authority.
    if target == "complété" and protocol.get("status", "") != "actif":
        raise _inactive_protocol_refusal(protocol)
    if target == "à_venir":
        blocked = protocol_model.step_reopen_refusal(protocol, step)
        if blocked is not None:
            message, reason = blocked
            if reason == "protocole_non_actif":
                raise _inactive_protocol_refusal(protocol)
            raise ToolArgumentError("`status` refusé : " + message)

    task_id = step.get("linked_task_id") or None
    task_before = task_model.get_task(task_id) if task_id else None
    result, errors, outcome = protocol_service.set_step_status(
        protocol_id, step_id, target, expected_etag=expected)
    _raise_if_stale(
        errors, tool="update_protocol_step", subject=_STEP_SUBJECT,
        reread=lambda: _stored_step(protocol_id, step_id),
    )
    if errors:
        if _is_inactive_error(errors):
            raise _inactive_protocol_refusal(
                _reread_protocol(protocol_id) or protocol)
        raise ToolArgumentError("`status` refusé : " + " ".join(errors))

    # RE-READ, never predicted: the cascade and the completion check run
    # after the step's commit and report rather than raise.
    after = _reread_protocol(protocol_id)
    task_after = task_model.get_task(task_id) if task_id else None
    step_after = next((s for s in (after or {}).get("steps") or []
                       if s.get("id") == step_id), None)
    protocol_before = protocol.get("status", "")
    protocol_after = (after or {}).get("status", "") if after else ""
    change = {
        "requested": True,
        "step_status_before": before,
        "step_status_after": (step_after or {}).get("status", ""),
        "task_id": task_id,
        "task_status_before": (task_before or {}).get("status", ""),
        "task_status_after": (task_after or {}).get("status", ""),
        "task_sync": outcome.get("task_sync") or "none",
        "protocol_status_before": protocol_before,
        "protocol_status_after": protocol_after,
        "protocol_closed": (
            protocol_before == "actif" and protocol_after == "complété"
            if after else bool(outcome.get("protocol_closed"))),
        "protocol_reopened": (
            protocol_before != "actif" and protocol_after == "actif"
            if after else bool(outcome.get("protocol_reopened"))),
        "note": "",
    }
    if after is None or step_after is None or (task_id and task_after is None):
        change["note"] = (
            "L'étape est enregistrée, mais son état, celui de sa tâche liée "
            "ou celui de son protocole n'a pas pu être relu après "
            "l'écriture (ou la tâche est introuvable) : les valeurs "
            "« after » vides ne disent rien. Vérifiez avec "
            "list_protocol_steps."
        )
    bumped = False
    if outcome.get("task_sync") == "synced":
        # The collection the TASK lives in — « Général » included (a task
        # stored without a dossier, linked before lot 1a refused moving a
        # linked task): the model's own bump used the task's, and an `or`
        # falling back to the protocol's dossier would bump — and report —
        # a collection the task is not in. The protocol's dossier only when
        # the task could not be read at all.
        known = task_after or task_before
        bumped = _bump_task_collection(
            known.get("dossier_id") if known is not None
            else protocol.get("dossier_id"))
    return _step_edit_payload(
        protocol, step, result, changed=["status"], date_confirmed_now=False,
        linked=_no_linked_task(result), status_change=change, wrote=True,
        bumped=bumped, after=after)


def _step_edit_payload(
    protocol: dict, before: dict, step: dict, *, changed: list[str],
    date_confirmed_now: bool, linked: dict, status_change: dict,
    wrote: bool, already: str = "", bumped: Optional[bool] = None,
    after: Any = _UNCHANGED,
) -> dict:
    """*after* — the protocol re-read after the write (the status path has
    it already); re-read here when not given, the stored one on a no-op."""
    dossier_id = protocol.get("dossier_id") or ""
    if after is _UNCHANGED:
        after = _reread_protocol(protocol.get("id", "")) if wrote else protocol
    if bumped is None:
        bumped = bool(linked.get("ctag_bumped"))
    synced = linked.get("outcome") == "aligned" or (
        status_change.get("task_sync") == "synced")
    payload: dict[str, Any] = {
        "updated": True,
        "entity_type": "protocol_step",
        "entity": _step_entity(protocol, step),
        "changed_fields": changed,
        "date_confirmed_now": date_confirmed_now,
        "linked_task": linked,
        "status_change": status_change,
        "protocol_etag": concurrency.etag_of(after) if after else "",
        "ctag_bumped": bumped,
        "dav_synced": bumped and _dav_visible(dossier_id),
        "warnings": [],
    }
    warnings = payload["warnings"]
    if not wrote:
        if already:
            warnings.append(
                f"L'étape est déjà « {before.get('status', '')} » — "
                f"« {already} » ne change rien : rien n'a été modifié."
            )
        else:
            warnings.append(
                "Toutes les valeurs envoyées étaient déjà enregistrées : "
                "rien n'a été modifié."
            )
        return payload
    if status_change.get("protocol_closed"):
        warnings.append(
            "C'était la dernière étape ouverte : le PROTOCOLE ENTIER est "
            "passé à « complété » (fermeture automatique). Ses étapes "
            "n'apparaîtront plus dans get_agenda ; rouvrir une de ses "
            "étapes (status « à_venir ») le réactive."
        )
    if status_change.get("protocol_reopened"):
        warnings.append(
            "Le protocole, fermé automatiquement à sa dernière étape, est de "
            "nouveau actif : ses échéances reparaissent dans get_agenda."
        )
    sync = status_change.get("task_sync")
    if sync == "skipped_cancelled":
        warnings.append(
            "La tâche liée est annulée : elle n'a pas été modifiée.")
    elif sync in ("failed", "missing"):
        warnings.append(
            "La tâche liée n'a pas pu être mise à jour (ou est introuvable "
            "ou illisible) — vérifiez-la avec list_tasks. L'étape, elle, "
            "est enregistrée.")
    outcome = linked.get("outcome")
    if outcome == "diverged":
        warnings.append(
            "La tâche liée garde sa propre échéance, modifiée à la main : "
            "elle n'a pas été déplacée.")
    elif outcome in ("failed", "missing"):
        warnings.append(
            "La tâche liée n'a pas pu suivre la nouvelle échéance (ou est "
            "introuvable ou illisible) — vérifiez-la avec list_tasks.")
    if synced and not bumped:
        warnings.append(
            "La tâche liée est enregistrée, mais la synchronisation DavX5 "
            "n'a pas pu être déclenchée : elle apparaîtra sur l'appareil au "
            "prochain changement dans ce dossier. Ne pas réessayer.")
    if date_confirmed_now:
        warnings.append(
            "Cette date est maintenant CONFIRMÉE : un changement de la date "
            "de début du protocole ne la déplacera plus.")
    if after is None:
        warnings.append(
            "L'étape est enregistrée, mais le protocole n'a pas pu être "
            "relu pour en rendre l'etag (protocol_etag vide).")
    return payload


# ════════════════════════════════════════════════════════════════════════
# Lecture du CONTENU d'un document (2026-08)
# ════════════════════════════════════════════════════════════════════════

# ── 48. get_document_text (read) ────────────────────────────────────────

_DOCX_MIME = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
_PAGE_RANGE_RE = re.compile(r"^(\d{1,5})(?:-(\d{1,5}))?$")


def _parse_page_range(args: dict) -> tuple[int, Optional[int]]:
    """"4" = from page 4 onward; "2-6" = that inclusive range; absent = 1.."""
    raw = (args.get("page_range") or "").strip()
    if not raw:
        return 1, None
    match = _PAGE_RANGE_RE.match(raw)
    if not match:
        raise ToolArgumentError(
            f"page_range invalide : « {raw} ». Formats admis : « 4 » "
            "(à partir de la page 4) ou « 2-6 » (plage inclusive, base 1)."
        )
    first = int(match.group(1))
    last = int(match.group(2)) if match.group(2) else None
    if first < 1 or (last is not None and last < first):
        raise ToolArgumentError(
            f"page_range invalide : « {raw} » (base 1, borne de fin ≥ début)."
        )
    return first, last


_UNREADABLE_MESSAGES_FR = {
    "too_large": (
        "Ce document fait {size} — au-delà du plafond de "
        "{cap} pour l'extraction de texte par cet outil. Consultez-le "
        "dans l'application (fiche du document)."
    ),
    "unsupported_type": (
        "Type « {file_type} » : l'extraction de texte couvre le PDF et le "
        ".docx seulement. Consultez ce document dans l'application."
    ),
    "encrypted": (
        "Ce PDF est chiffré (protégé par mot de passe) — son texte ne peut "
        "pas être extrait. Consultez-le dans l'application."
    ),
    "invalid_pdf": (
        "Ce fichier ne se lit pas comme un PDF valide. Consultez-le dans "
        "l'application."
    ),
    "invalid_docx": (
        "Ce fichier ne se lit pas comme un .docx valide. Consultez-le dans "
        "l'application."
    ),
    "download_failed": (
        "Le fichier n'a pas pu être lu depuis le stockage. Réessayez ; si "
        "l'erreur persiste, vérifiez le document dans l'application."
    ),
    "no_storage_path": (
        "La fiche du document ne référence aucun fichier stocké — un "
        "enregistrement incomplet. Vérifiez-le dans l'application."
    ),
}


def _unreadable(doc: dict, reason: str) -> dict:
    size = document_model.format_file_size(int(doc.get("file_size") or 0))
    message = _UNREADABLE_MESSAGES_FR[reason].format(
        size=size,
        cap=document_model.format_file_size(
            document_model.DOCUMENT_TEXT_MAX_BYTES
        ),
        file_type=doc.get("file_type", ""),
    )
    return {
        "found": True,
        "readable": False,
        "document_id": doc.get("id", ""),
        "file_type": doc.get("file_type", ""),
        "reason": reason,
        "file_size_display": size,
        "message": message,
    }


def _docx_segments(paragraphs: list[str], cap: int) -> list[str]:
    """Greedy-pack paragraphs into segments of at most *cap* characters.

    A .docx has no native page concept the stdlib can see, so the
    « pages » of a .docx are these computed segments — deterministic for a
    given document, which is what makes page_range/next_page paging honest.
    A single paragraph longer than the cap is hard-split so every segment
    is ≤ cap by construction.
    """
    segments: list[str] = []
    current = ""
    for paragraph in paragraphs:
        while len(paragraph) > cap:
            if current:
                segments.append(current)
                current = ""
            segments.append(paragraph[:cap])
            paragraph = paragraph[cap:]
        candidate = f"{current}\n{paragraph}" if current else paragraph
        if len(candidate) > cap:
            segments.append(current)
            current = paragraph
        else:
            current = candidate
    if current:
        segments.append(current)
    return segments


def _pdf_pages_payload(result) -> dict:
    """The page window of a READABLE ``pdf_text.PdfTextResult`` — the shape
    get_document_text returns, shared with get_admin_receipt."""
    return {
        "pagination_unit": "page",
        "page_count": result.page_count,
        "pages": [
            {
                "page": p.page,
                "text": p.text,
                "has_text": p.has_text,
                "page_truncated": p.page_truncated,
            }
            for p in result.pages
        ],
        "pages_without_text": result.pages_without_text,
        "truncated": result.truncated,
        "next_page": result.next_page,
        "warnings": result.warnings,
    }


def get_document_text(args: dict) -> dict:
    document_id = (args.get("document_id") or "").strip()
    first, last = _parse_page_range(args)
    doc = document_model.get_document(document_id)
    if doc is None:
        return {"found": False, "document_id": document_id}

    file_type = doc.get("file_type", "")
    if file_type not in ("application/pdf", _DOCX_MIME):
        return _unreadable(doc, "unsupported_type")

    data, reason = document_model.get_document_bytes(document_id)
    if data is None:
        # `not_found` cannot happen here (the metadata read above succeeded
        # moments ago); everything else maps onto the honest-refusal branch.
        return _unreadable(doc, reason if reason != "not_found" else "download_failed")

    base = {
        "found": True,
        "readable": True,
        "document_id": document_id,
        "display_name": doc.get("display_name", ""),
        "file_type": file_type,
    }

    if file_type == "application/pdf":
        result = pdf_text.extract_pdf_pages(
            data,
            first_page=first,
            last_page=last,
            char_cap=DOCUMENT_TEXT_MAX_CHARS,
        )
        if not result.readable:
            return _unreadable(doc, result.reason)
        return {**base, **_pdf_pages_payload(result)}

    # .docx — computed segments (each ≤ the per-call cap by construction, so
    # exactly one segment is returned per call past the first small ones).
    try:
        paragraphs = pdf_text.extract_docx_text(data)
    except pdf_text.DocumentTextError as exc:
        return _unreadable(doc, exc.reason)
    segments = _docx_segments(
        [p for p in paragraphs], DOCUMENT_TEXT_MAX_CHARS
    )
    count = len(segments)
    warnings: list[str] = []
    if first > count:
        window: list[str] = []
        start = first
        warnings.append(f"first_page_beyond_document:{count}")
    else:
        start = first
        window = segments[first - 1 : (last if last is not None else count)]
    pages = []
    remaining = DOCUMENT_TEXT_MAX_CHARS
    stopped_before: Optional[int] = None
    for offset, text in enumerate(window):
        number = start + offset
        if len(text) > remaining:
            stopped_before = number
            break
        remaining -= len(text)
        pages.append(
            {
                "page": number,
                "text": text,
                "has_text": bool(text.strip()),
                "page_truncated": False,
            }
        )
    end_covered = stopped_before - 1 if stopped_before else (
        start + len(window) - 1 if window else first - 1
    )
    requested_end = last if last is not None else count
    truncated = stopped_before is not None and end_covered < min(
        requested_end, count
    )
    next_page = (
        stopped_before
        if truncated
        else (end_covered + 1 if end_covered < count else None)
    )
    return {
        **base,
        "pagination_unit": "segment",
        "page_count": count,
        "pages": pages,
        "pages_without_text": [
            p["page"] for p in pages if not p["has_text"]
        ],
        "truncated": truncated,
        "next_page": next_page,
        "warnings": warnings,
    }


# ── Analyse documentaire (SPEC Phase K §8-9) ─────────────────────────────
#
# ⚠ ÉCART ASSUMÉ avec la §9.2 : elle décrivait `analyser_document`, qui
# ENFILE une tâche et rend « en_attente ». Rien n'enfile ici : le modèle
# analyse, puis ENREGISTRE, synchrone. Le champ garde son `statut` pour
# qu'un pipeline asynchrone futur s'y branche sans migration.

_ANALYSE_ECHO = (
    "nature_detectee", "sous_nature", "famille", "privileges",
    "niveau_protection", "confiance", "confirme", "categorie_precedente",
    "categorie_remplacee", "remplace_un_choix_du_juriste",
    # D25 — la catégorie du juriste gardée, et l'écart s'il y en a un.
    "categorie_derivee", "categorie_conservee", "divergence_categorie",
    "champs_attendus_absents", "alerte_dispositif_detecte",
    "alerte_renonciation_possible", "analyse_id",
)

# Liste blanche EXPLICITE, jamais `**args` : `record_analyse` écrit un
# document complet, et un `id` ou un `category` transmis corromprait le champ
# sans changer le chemin du document (le piège du lot Q).
_ANALYSE_INPUTS = (
    "sous_nature", "privileges", "resume", "numero_dossier_cour", "tribunal",
    "district_judiciaire", "auteur", "parties_mentionnees",
    "date_document_str", "date_signature_str", "contient_dispositif",
    "dispositif", "indices_protection", "langue_detectee", "confiance",
    "extraction_tronquee",
    # Annexe C — les deux axes du droit de la preuve, plus l'apparence
    # d'original et la qualité de reconnaissance. Ajoutés au SCHÉMA le
    # 2026-08-27 et oubliés ICI : la compréhension de liste plus bas les
    # jetait donc en silence, si bien qu'un champ annoncé au modèle
    # n'atteignait jamais Firestore. Aucune erreur, aucun avertissement —
    # seulement une carte d'analyse incomplète que rien ne reliait à un
    # schéma. La vérification de l'époque portait sur `_analyse_derivee`
    # en direct, c'est-à-dire à côté de la frontière où le défaut vivait.
    "moyen_preuve", "qualification_ecrit", "parait_original",
    "qualite_reconnaissance",
)


# What the analysis cache and its journal entry record as the analyser
# (`analyse.modele`, shown « (connecteur MCP) » on the edit form). A
# CONSTANT: the handler used to read `args.get("_modele")`, an argument no
# schema admits (`additionalProperties: false`), so every connector
# analysis was journaled with an EMPTY model, silently (lot 2 design,
# handlers row; completeness critic of lot 2A).
_ANALYSIS_MODEL_LABEL = "connecteur MCP"


def record_document_analysis(args: dict) -> dict:
    return run_write(
        "record_document_analysis",
        args,
        lambda: _record_document_analysis_impl(args),
    )


_DOCUMENT_ANALYSIS_SUBJECT = "Ce document a été modifié"


def _record_document_analysis_impl(args: dict) -> dict:
    document_id = (args.get("document_id") or "").strip()
    existing = _read_for_write(
        document_model.get_document_strict, document_id,
        unreadable="Le document n'a pas pu être lu — réessayez. Rien n'a "
                   "été écrit.")
    if existing is None:
        raise ToolArgumentError(
            f"Document introuvable : {document_id}. L'identifiant provient "
            "de list_documents."
        )

    # Construite PAR PRÉSENCE : une clé absente n'entre pas, donc elle ne
    # peut pas écraser. Une clé présente et vide reste une instruction.
    sortie = {k: args[k] for k in _ANALYSE_INPUTS if k in args}

    dossier = None
    if existing.get("dossier_id"):
        dossier = dossier_model.get_dossier(existing["dossier_id"])

    # ⚠ Les gardes du modèle sont rejouées ICI, avant qu'il ne soit
    # atteint, pour que le refus nomme le code fautif — « sous-nature
    # inconnue : X » plutôt qu'une erreur de modèle nue. Un appel EST une
    # écriture — il n'existe aucun aperçu —, donc son refus doit être
    # immédiatement réparable par l'appelant, sans second aller-retour.
    # The version the call is judged on (finitions, contracts-6): the
    # caller's `expected_etag` (list_documents), refused here when stale;
    # omitted, the handler's OWN read — a lawyer's edit or confirmation of
    # the analysis landing before the model's transaction is refused,
    # never silently replaced.
    expected = _expected_etag(args, existing, tool="record_document_analysis",
                              subject=_DOCUMENT_ANALYSIS_SUBJECT)
    champ, erreurs = document_model._analyse_derivee(
        sortie, document=existing, dossier=dossier
    )
    if erreurs:
        raise ToolArgumentError(" ".join(erreurs))


    updated, erreurs = document_model.record_analyse(
        document_id,
        sortie,
        declenche_par="mcp",
        modele=_ANALYSIS_MODEL_LABEL,
        dossier=dossier,
        expected_etag=expected,
    )
    _raise_if_stale(
        erreurs, tool="record_document_analysis",
        subject=_DOCUMENT_ANALYSIS_SUBJECT,
        reread=lambda: document_model.get_document(document_id),
    )
    if erreurs or updated is None:
        raise ToolArgumentError(" ".join(erreurs or ["Enregistrement refusé."]))

    stocke = updated.get("analyse") or {}
    # ⚠ La ligne de journal est posée APRÈS un commit, donc elle ne doit
    # JAMAIS pouvoir lever : `endpoint._tools_call` a un `except
    # Exception` de dernier recours, qui rapporterait comme ÉCHOUÉE
    # une écriture déjà commise — après quoi
    # le modèle réessaie et ajoute une SECONDE entrée au journal. C'est
    # le piège que le dépôt documente pour le bump de CTag ; il vaut
    # pour tout ce qui suit un commit. (Vécu le 2026-08-27 : un appel
    # sans son argument `outcome`, et le juriste a lu « échec » sur une
    # analyse parfaitement enregistrée.)
    try:
        from utils.logging_setup import log_mcp_event

        log_mcp_event(
            "mcp_document_analysed",
            "success",
            tool="record_document_analysis",
            document_id=document_id,
            sous_nature=stocke.get("sous_nature", ""),
            niveau_protection=stocke.get("niveau_protection"),
            categorie_remplacee=bool(stocke.get("categorie_remplacee")),
            categorie_conservee=bool(stocke.get("categorie_conservee")),
            divergence_categorie=bool(stocke.get("divergence_categorie")),
            # Revue de D25 : ce passage a remplacé une analyse que l'avocat
            # avait confirmée — il repart présumé (booléen, jamais qui).
            confirmation_precedente=bool(stocke.get("confirmation_precedente")),
        )
    except Exception:  # jamais au prix de l'écriture
        # Mais jamais en silence non plus : une ligne d'audit qui
        # disparaît sans trace est le second défaut, pas la réparation du
        # premier.
        from utils.logging_setup import log_unexpected

        log_unexpected("mcp_document_analysed logging failed")
    return {
        "recorded": True,
        "document_id": document_id,
        "display_name": updated.get("display_name") or updated.get("filename") or "",
        "category": updated.get("category", ""),
        # Normalized like every document row: a category the analysis KEPT
        # (D25) may be a legacy one with no stored source — it reads
        # « juriste », never "".
        "category_source": _category_source(updated),
        "analyse": {k: stocke.get(k) for k in _ANALYSE_ECHO if k in stocke},
        "entity": {"id": document_id, "etag": concurrency.etag_of(updated)},
        "warnings": _analyse_warnings(stocke),
    }


def _analyse_warnings(champ: dict) -> list[str]:
    """Ce que l'appelant doit lire, en français, hors du champ.

    *champ* est le cache STOCKÉ (la décision du modèle, prise sur sa
    lecture transactionnelle), jamais la prédiction du gestionnaire : un
    choix du juriste atterri entre les deux est ce qu'il faut dire. Les
    catégories nommées sont du vocabulaire, jamais un extrait du document.
    """
    out: list[str] = []
    ancienne = str(champ.get("categorie_precedente") or "")
    derivee = str(
        champ.get("categorie_derivee") or champ.get("nature_detectee") or "")
    conservee = bool(champ.get("categorie_conservee"))
    if conservee and champ.get("divergence_categorie"):
        # D25 — l'écart dit, jamais tranché ici.
        out.append(
            f"Catégorie du juriste CONSERVÉE : « {ancienne} » — choisie ou "
            "confirmée par lui, ou posée avant ce suivi et tenue pour la "
            f"sienne — n'est pas remplacée ; la sous-nature dériverait "
            f"« {derivee} ». L'écart est signalé sur la fiche du document : "
            "dites-le au juriste ; lui seul tranche."
        )
    elif (
        champ.get("categorie_remplacee")
        and str(champ.get("categorie_precedente_source") or "juriste")
        == "juriste"
    ):
        # Ce qu'une analyse remplace encore sous la source « juriste »
        # n'était le choix de personne (D25 garde le sien) : dit ainsi,
        # jamais « un choix du juriste ».
        out.append(
            f"La catégorie « {ancienne} », qui n'était enregistrée ni comme "
            "choisie ni comme confirmée par le juriste, est remplacée par "
            f"« {derivee} ». La précédente reste au journal des analyses."
        )
    absents = champ.get("champs_attendus_absents") or []
    if absents:
        out.append(
            "Mentions attendues absentes : " + ", ".join(absents)
            + ". Une absence est un signal, pas une lacune à combler."
        )
    if champ.get("alerte_dispositif_detecte"):
        out.append(
            "Ce procès-verbal paraît porter le jugement lui-même — un "
            "jugement rendu à l'audience fait courir les délais d'appel. "
            "Signalé, non calculé."
        )
    if champ.get("alerte_renonciation_possible"):
        out.append(
            "Renonciation possible : le document porte des marques d'un "
            "régime protégé alors que sa nature le présume communiqué."
        )
    if champ.get("confirmation_precedente"):
        # Revue de D25 — les deux confirmations sont distinctes : celle de
        # la CATÉGORIE survit (la catégorie reste la sienne), celle de
        # l'ANALYSE couvrait le passage précédent et ne se reporte jamais —
        # ce passage repart présumé (models.document.record_analyse la
        # consigne en `confirmation_precedente`). Ni nom, ni date, ni
        # contenu : ce qui s'est passé, et qui tranche.
        out.append(
            "Analyse PRÉSUMÉE : le juriste avait confirmé l'analyse "
            "précédente de ce document ; dites-lui « votre confirmation "
            "couvrait l'analyse précédente, pas celle-ci ». La fiche la "
            "montre « Présumée », alertes affichées, jusqu'à ce qu'il la "
            "confirme ou la corrige dans l'application."
            + (" La catégorie, elle, reste la sienne." if conservee else "")
        )
    elif conservee:
        out.append(
            "Analyse PRÉSUMÉE (sous-nature, régime) jusqu'à ce que l'avocat "
            "la confirme dans l'application ; la catégorie, elle, reste la "
            "sienne."
        )
    else:
        out.append(
            "Classification PRÉSUMÉE. Elle est visible dans l'application "
            "avec cette mention jusqu'à confirmation par l'avocat, qui est le "
            "seul geste pouvant la lever."
        )
    return out


# ══════════════════════════════════════════════════════════════════════
# Lot 2A (T7) — FILES: update_document, move_documents, manage_folder
# ══════════════════════════════════════════════════════════════════════
#
# Documents and folders are NOT DAV-exposed: no CTag anywhere here, and the
# payloads declare no ctag key (a sync that does not exist is never claimed).
# The models hold the rules — every write below is ONE transaction that
# reads what it writes (models/document.update_metadata, move_documents_bulk,
# models/folder.create_folder/rename_folder/move_folder) — and the handlers
# repeat the guards a caller can trip, in French, naming the field, never
# quoting what was sent.

_DOCUMENT_SUBJECT = "Ce document a été modifié"
_FOLDER_SUBJECT = "Ce dossier de classement a été modifié"
_DOCUMENT_EDIT_KEYS = (
    "display_name", "document_date", "tags", "folder_id", "category",
)
_DOCUMENT_NOT_FOUND = (
    "Document introuvable. Prenez son identifiant dans list_documents — "
    "rien n'a été modifié."
)
_DOCUMENT_ANALYSED_CATEGORY = (
    "`category` refusé : ce document porte une analyse, et sa catégorie en "
    "DÉRIVE. Pour la changer, enregistrez une nouvelle analyse "
    "(record_document_analysis) — ou laissez le juriste la corriger dans "
    "l'application. Rien n'a été modifié."
)
# D18 (2026-09-28): the rule named, never the category's value. A LEGACY
# category (no marker, anything but « autre ») is refused as HELD to be the
# lawyer's — nothing recorded whether he chose it — so the text says « or
# posed before this tracking », never « he chose it » as a fact.
# D25 (2026-09-29): judged BEFORE the analysis rule, and it says that an
# analysis would keep his category too — so a caller does not go and record
# one to get past this refusal.
_DOCUMENT_LAWYERS_CATEGORY = (
    "`category` refusé : la catégorie de ce document a été choisie ou "
    "confirmée par le juriste dans l'application — ou posée avant ce suivi, "
    "et tenue pour la sienne —, et une catégorie présumée "
    "ne remplace jamais la sienne (list_documents : category_set_by_lawyer). "
    "Une analyse la garderait aussi (record_document_analysis ne remplace "
    "pas la sienne). Si elle vous semble erronée, dites-le au juriste ; lui "
    "seul la corrige. Rien n'a été modifié."
)
_DOCUMENT_FOLDER_UNKNOWN = (
    "`folder_id` refusé : ce dossier de classement n'existe pas dans le "
    "dossier du document. Prenez son identifiant dans list_documents "
    "(include_folders) ; \"\" désigne la racine. Rien n'a été modifié."
)


def _read_document(document_id: str) -> dict:
    """The document an edit is about — « introuvable » only when the store
    SAID so (``get_document`` answers ``None`` on a read error too), and a
    slashed id never reaches the store (``is_addressable_id``: it would name
    a record deeper in the tree)."""
    if not document_model.is_addressable_id(document_id):
        raise ToolArgumentError(_DOCUMENT_NOT_FOUND)
    try:
        doc = document_model.get_document_strict(document_id)
    except Exception:
        raise ToolArgumentError(
            "Lecture du document impossible — réessayez. Rien n'a été "
            "modifié."
        )
    if doc is None:
        raise ToolArgumentError(_DOCUMENT_NOT_FOUND)
    return doc


def _clean_document_tags(raw: Any) -> list[str]:
    """The tag list as it will be STORED — or a refusal naming the rule.

    Refused rather than repaired: a comma (the application's form splits
    tags on commas, so the next web save would cut the tag in two), an
    empty tag, a tag named twice, over-length, text the sanitizer would
    strip. Edge spaces are trimmed — exactly what the form stores."""
    if not isinstance(raw, list) or not all(isinstance(t, str) for t in raw):
        raise ToolArgumentError("`tags` doit être une liste de textes.")
    if len(raw) > DOCUMENT_TAGS_MAX:
        raise ToolArgumentError(
            f"`tags` : {DOCUMENT_TAGS_MAX} étiquettes au plus ({len(raw)} "
            "reçues)."
        )
    tags: list[str] = []
    for position, item in enumerate(raw, start=1):
        tag = item.strip()
        where = f"`tags` (étiquette n° {position})"
        if not tag:
            raise ToolArgumentError(
                f"{where} : une étiquette vide n'est pas acceptée.")
        if "," in tag:
            raise ToolArgumentError(
                f"{where} : une virgule n'est pas acceptée — l'application "
                "sépare les étiquettes sur les virgules et la couperait en "
                "deux au prochain enregistrement. Envoyez deux étiquettes."
            )
        if len(tag) > document_model.TAG_MAX:
            raise ToolArgumentError(
                f"{where} : {document_model.TAG_MAX} caractères au plus.")
        if not _survives_storage(tag, document_model.TAG_MAX):
            raise ToolArgumentError(
                f"{where} : du texte entre chevrons serait supprimé à "
                f"l'enregistrement. {_CHEVRON_ADVICE}"
            )
        if tag in tags:
            raise ToolArgumentError(
                f"{where} : cette étiquette figure déjà dans la liste.")
        tags.append(tag)
    return tags


def _document_entity(doc: dict) -> dict:
    source = _category_source(doc)
    return {
        "id": doc.get("id", ""),
        "dossier_id": doc.get("dossier_id") or "",
        "display_name": doc.get("display_name", "") or "",
        "category": doc.get("category", "") or "",
        "category_source": source,
        "category_presumee": source in ("analyse", "mcp"),
        "category_set_by_lawyer": document_model.category_set_by_lawyer(doc),
        "tags": list(doc.get("tags") or []),
        "document_date": date_str(_as_utc(doc.get("document_date"))),
        "folder_id": doc.get("folder_id") or None,
        # The document AS STORED after this call — the next edit's etag.
        "etag": concurrency.etag_of(doc),
    }


def _document_edit_payload(
    doc: dict, *, changed: list[str], warnings: list[str],
) -> dict:
    if not changed:
        warnings = warnings + [
            "Toutes les valeurs envoyées étaient déjà enregistrées : rien "
            "n'a été modifié."
        ]
    return {
        "updated": True,
        "entity_type": "document",
        "entity": _document_entity(doc),
        "changed_fields": changed,
        "warnings": warnings,
    }


# ── update_document (WRITE) ─────────────────────────────────────────────

def update_document(args: dict) -> dict:
    return run_write(
        "update_document", args, lambda: _update_document_impl(args))


def _update_document_impl(args: dict) -> dict:
    document_id = (args.get("document_id") or "").strip()
    if not document_id:
        raise ToolArgumentError("`document_id` est requis.")
    existing = _read_document(document_id)
    if not any(key in args for key in _DOCUMENT_EDIT_KEYS):
        raise ToolArgumentError(
            "Aucun champ à modifier : nommez au moins display_name, "
            "document_date, tags, folder_id ou category. Les notes internes "
            "— le texte du juriste — ne s'écrivent pas ici."
        )

    # EXPLICIT whitelist, presence-based: an absent key is left alone, a
    # present one replaces. Never notes_internes (the lawyer's field), never
    # a provenance key — the schema refuses them, and the payload is built
    # key by key so no argument can reach the model unnamed.
    data: dict[str, Any] = {}
    if "display_name" in args:
        name = _clean_entity_text(
            args.get("display_name") or "", "display_name",
            limit=document_model.DISPLAY_NAME_MAX)
        if not name:
            raise ToolArgumentError("« display_name » ne peut pas être vide.")
        data["display_name"] = name
    if "document_date" in args:
        # "" clears; anything else must be a real YYYY-MM-DD — a typo is
        # refused, never read as « clear the date ».
        data["document_date"] = _write_date(
            args, "document_date", required=False)
    if "tags" in args:
        data["tags"] = _clean_document_tags(args.get("tags"))
    if "category" in args:
        category = args.get("category")
        if category not in document_model.CATEGORY_CHOICES:
            raise ToolArgumentError(
                "`category` : valeur hors vocabulaire. Valeurs admises : "
                + ", ".join(document_model.CATEGORY_CHOICES)
                + ". Rien n'a été modifié."
            )
        data["category"] = category
    moving = "folder_id" in args
    target = ((args.get("folder_id") or "").strip() or None) if moving else None
    if target is not None and not document_model.is_addressable_id(target):
        raise ToolArgumentError(_DOCUMENT_FOLDER_UNKNOWN)

    # What would CHANGE — computed by the model's own comparison, so a value
    # already stored is not a change here either (a date posted back as
    # YYYY-MM-DD, a category equal to the read-migrated default).
    diff = set(document_model._changed_metadata(existing, data))
    if moving and (existing.get("folder_id") or None) != target:
        diff.add("folder_id")
    changed = [k for k in _DOCUMENT_EDIT_KEYS if k in diff]
    if not changed:
        return _document_edit_payload(existing, changed=[], warnings=[])
    # The lawyer's rule FIRST (D25): on an analysed document whose category
    # is his, a new analysis keeps it too — pointing the caller to
    # record_document_analysis would send it to a path that cannot change
    # it. The remedy is to tell him.
    if "category" in changed and document_model.category_set_by_lawyer(existing):
        raise ToolArgumentError(_DOCUMENT_LAWYERS_CATEGORY)
    if "category" in changed and document_model.has_analysis(existing):
        raise ToolArgumentError(_DOCUMENT_ANALYSED_CATEGORY)

    expected = _expected_etag(
        args, existing, tool="update_document", subject=_DOCUMENT_SUBJECT)
    kwargs: dict[str, Any] = {"expected_etag": expected, "source": "mcp"}
    if moving:
        kwargs["folder_id"] = target
    updated, errors, _wrote = document_model.update_metadata(
        document_id, data, **kwargs)
    _raise_if_stale(
        errors, tool="update_document", subject=_DOCUMENT_SUBJECT,
        reread=lambda: document_model.get_document(document_id),
    )
    if errors:
        # The model's words, rephrased where the connector has a better
        # remedy to name (an analysis landed meanwhile; the folder vanished).
        if document_model.MCP_CATEGORY_ON_LAWYERS in errors:
            # The lawyer chose or confirmed it between the read and the
            # commit (the model judged it on its transactional read).
            raise ToolArgumentError(_DOCUMENT_LAWYERS_CATEGORY)
        if document_model.MCP_CATEGORY_ON_ANALYSED in errors:
            raise ToolArgumentError(_DOCUMENT_ANALYSED_CATEGORY)
        if document_model.TARGET_FOLDER_NOT_FOUND in errors:
            raise ToolArgumentError(_DOCUMENT_FOLDER_UNKNOWN)
        raise ToolArgumentError("; ".join(errors))

    warnings: list[str] = []
    if "category" in changed and _category_source(existing) == "juriste":
        # D18: a lawyer-set category was refused above; what remains under
        # « juriste » is a category nobody is recorded as having CHOSEN —
        # an upload left on its default, a generation's, or the « autre »
        # (or blank) of a document older than the marker (any OTHER legacy
        # category reads as the lawyer's and was refused). Said, never
        # called « a choice ».
        warnings.append(
            f"La catégorie « {existing.get('category') or ''} » n'était "
            "enregistrée ni comme choisie ni comme confirmée par le juriste "
            "(valeur par défaut, catégorie d'une génération, ou « autre » "
            "d'un document antérieur à ce suivi) : elle est remplacée, et la "
            "nouvelle reste PRÉSUMÉE jusqu'à ce qu'il la confirme dans "
            "l'application."
        )
    return _document_edit_payload(updated, changed=changed, warnings=warnings)


# ── move_documents (WRITE) ──────────────────────────────────────────────

def move_documents(args: dict) -> dict:
    return run_write(
        "move_documents", args, lambda: _move_documents_impl(args))


def _move_documents_impl(args: dict) -> dict:
    dossier_id, _dossier = _resolve_write_dossier(args, required=True)
    raw = args.get("document_ids")
    if not isinstance(raw, list) or not raw:
        raise ToolArgumentError(
            "`document_ids` doit nommer au moins un document.")
    if len(raw) > DOCUMENT_MOVE_MAX:
        raise ToolArgumentError(
            f"`document_ids` : {DOCUMENT_MOVE_MAX} documents au plus par "
            f"appel ({len(raw)} reçus). Découpez le déplacement."
        )
    ids: list[str] = []
    seen: dict[str, int] = {}
    for position, item in enumerate(raw, start=1):
        doc_id = str(item or "").strip()
        if not doc_id:
            raise ToolArgumentError(
                f"`document_ids` (position {position}) : identifiant vide.")
        if doc_id in seen:
            # The WHOLE call: one row named twice has no single outcome to
            # report. Positions, never the id — it is the caller's string.
            raise ToolArgumentError(
                f"`document_ids` nomme deux fois le même document (positions "
                f"{seen[doc_id]} et {position}). Un déplacement nomme chaque "
                "document une seule fois : retirez le doublon et renvoyez la "
                "liste. Rien n'a été déplacé."
            )
        seen[doc_id] = position
        ids.append(doc_id)

    target = (args.get("folder_id") or "").strip() or None
    path, role = "", ""
    if target is not None:
        # Read the tree FIRST — fail closed — to name the target and its
        # role; the model re-checks the folder inside its transaction.
        try:
            folders = folder_model.list_dossier_folders(dossier_id)
        except Exception:
            raise ToolArgumentError(
                FOLDER_READ_ERROR + " Rien n'a été déplacé.")
        folder = next((f for f in folders if f.get("id") == target), None)
        if folder is None:
            raise ToolArgumentError(
                "`folder_id` : ce dossier de classement n'existe pas dans ce "
                "dossier. Prenez son identifiant dans list_documents "
                "(include_folders) ; \"\" désigne la racine. Rien n'a été "
                "déplacé."
            )
        path = _folder_paths(folders).get(target, folder.get("name") or "")
        role = folder_model.system_roles(folders).get(target, "")

    rows, errors = document_model.move_documents_bulk(dossier_id, ids, target)
    if errors:
        if errors == [document_model.TARGET_FOLDER_NOT_FOUND]:
            raise ToolArgumentError(
                "`folder_id` : ce dossier de classement vient de disparaître. "
                "Relisez l'arborescence (list_documents, include_folders). "
                "Rien n'a été déplacé."
            )
        raise ToolArgumentError(" ".join(errors))

    results = []
    counts = {"moved": 0, "unchanged": 0, "refused": 0}
    for row in rows:
        counts[row["outcome"]] += 1
        doc = row.get("doc")
        results.append({
            "document_id": row["id"],
            "outcome": row["outcome"],
            "reason": row["reason"],
            "previous_folder_id": row.get("previous_folder_id"),
            "etag": concurrency.etag_of(doc) if doc is not None else None,
        })
    warnings: list[str] = []
    if counts["refused"]:
        warnings.append(
            f"{counts['refused']} document(s) refusé(s) — voir `reason`. "
            "Corrigez la liste et renvoyez ces documents avec une NOUVELLE "
            "idempotency_key : rejouer la même clé rendrait ce rapport tel "
            "quel."
        )
    # The audit line of a batch: `mcp_write` fires with entity_id: None.
    # COUNTS ONLY, and after the commit it must never raise — the endpoint's
    # last-resort `except` would report a committed move as a failure.
    try:
        from utils.logging_setup import log_mcp_event

        shaped = loggable_id(dossier_id)
        log_mcp_event(
            "mcp_documents_moved", "success",
            requested=len(rows), moved=counts["moved"],
            unchanged=counts["unchanged"], refused=counts["refused"],
            **({"dossier_id": shaped} if shaped else {}),
        )
    except Exception:
        from utils.logging_setup import log_unexpected

        log_unexpected("mcp_documents_moved logging failed")
    return {
        "updated": True,
        "dossier_id": dossier_id,
        "target": {"folder_id": target, "path": path, "system_role": role},
        "requested": len(rows),
        "moved": counts["moved"],
        "unchanged": counts["unchanged"],
        "refused": counts["refused"],
        "results": results,
        "warnings": warnings,
    }


# ── manage_folder (WRITE) ───────────────────────────────────────────────

_FOLDER_ACTIONS = ("create", "rename", "move")
# The arguments each action takes — any other one is REFUSED, never ignored:
# a parent silently dropped from a rename (or a name from a move) would
# answer a question the caller did not ask.
_FOLDER_ACTION_ARGS = {
    "create": ("name", "parent_folder_id", "if_exists"),
    "rename": ("folder_id", "name", "expected_etag"),
    "move": ("folder_id", "parent_folder_id", "expected_etag"),
}
_FOLDER_REQUIRED_ARGS = {
    "create": ("name",),
    "rename": ("folder_id", "name"),
    "move": ("folder_id", "parent_folder_id"),
}
_FOLDER_ARGS = ("folder_id", "name", "parent_folder_id", "if_exists",
                "expected_etag")
_FOLDER_NOT_FOUND = (
    "Dossier de classement introuvable dans ce dossier. Prenez son "
    "identifiant dans list_documents (include_folders) — rien n'a été "
    "modifié."
)


def _folder_entity(folder: dict, path: Optional[str]) -> dict:
    return {
        "id": folder.get("id", ""),
        "dossier_id": folder.get("dossier_id", "") or "",
        "name": folder.get("name", "") or "",
        "parent_folder_id": folder.get("parent_folder_id") or None,
        "path": path,
        "system_role": str(folder.get("system_role") or ""),
        # The folder AS STORED after this call — the next edit's etag.
        "etag": concurrency.etag_of(folder),
    }


def _folder_path(folders: list[dict], folder: dict) -> Optional[str]:
    """*folder*'s « Parent / Enfant » over *folders*, with *folder* as it
    stands NOW substituted in (a rename or a move just written) — pure.
    ``None`` for a folder no root reaches (a parent cycle)."""
    pool = [folder if f.get("id") == folder.get("id") else f for f in folders]
    if not any(f.get("id") == folder.get("id") for f in pool):
        pool.append(folder)
    return _folder_paths(pool).get(folder.get("id") or "")


def _folder_payload(
    action: str, outcome: str, folder: dict, path: Optional[str], *,
    changed: list[str], warnings: Optional[list[str]] = None,
) -> dict:
    return {
        "action": action,
        "outcome": outcome,
        "entity_type": "folder",
        "entity": _folder_entity(folder, path),
        "changed_fields": changed,
        "warnings": list(warnings or []),
    }


def _read_tree(dossier_id: str) -> list[dict]:
    """The dossier's folders, fail CLOSED: an outage is never « no folder »."""
    try:
        return folder_model.list_dossier_folders(dossier_id)
    except Exception:
        raise ToolArgumentError(FOLDER_READ_ERROR + " Rien n'a été modifié.")


def manage_folder(args: dict) -> dict:
    return run_write("manage_folder", args, lambda: _manage_folder_impl(args))


def _manage_folder_impl(args: dict) -> dict:
    action = args.get("action")
    if action not in _FOLDER_ACTIONS:
        raise ToolArgumentError("`action` doit valoir create, rename ou move.")
    stray = [k for k in _FOLDER_ARGS
             if k in args and k not in _FOLDER_ACTION_ARGS[action]]
    if stray:
        raise ToolArgumentError(
            f"Avec action « {action} », "
            + ", ".join(f"`{k}`" for k in stray)
            + " ne s'applique pas : retirez-le. Rien n'a été modifié."
        )
    missing = [k for k in _FOLDER_REQUIRED_ARGS[action] if k not in args]
    if missing:
        raise ToolArgumentError(
            f"Avec action « {action} », "
            + ", ".join(f"`{k}`" for k in missing) + " est requis."
        )
    dossier_id, _dossier = _resolve_write_dossier(args, required=True)
    if action == "create":
        return _create_folder(args, dossier_id)
    return _edit_folder(args, dossier_id, action)


def _create_folder(args: dict, dossier_id: str) -> dict:
    name = args.get("name")
    parent = (args.get("parent_folder_id") or "").strip() or None
    reuse = args.get("if_exists") == "reuse"
    folder, errors = folder_model.create_folder(dossier_id, name, parent)
    if errors == [folder_model.DUPLICATE_HERE]:
        if not reuse:
            raise ToolArgumentError(
                folder_model.DUPLICATE_HERE + " Pour le reprendre tel quel, "
                "renvoyez l'appel avec if_exists « reuse ». Rien n'a été créé."
            )
        folders = _read_tree(dossier_id)
        found = folder_model.find_folder_named(folders, parent, name)
        if found is None:
            raise ToolArgumentError(
                "Le dossier de ce nom vient de changer. Relisez "
                "l'arborescence (list_documents, include_folders), puis "
                "réessayez. Rien n'a été créé."
            )
        return _folder_payload(
            "create", "reused", found, _folder_path(folders, found),
            changed=[],
        )
    if errors:
        raise ToolArgumentError(" ".join(errors) + " Rien n'a été créé.")
    # The path, best effort: the folder is COMMITTED — a failed re-read must
    # never turn it into a refusal (the endpoint would report a created
    # folder as a failure, and a retry would then refuse the duplicate).
    try:
        path = _folder_path(
            folder_model.list_dossier_folders(dossier_id), folder)
    except Exception:
        path = None
    return _folder_payload(
        "create", "created", folder, path,
        changed=["name", "parent_folder_id"],
    )


def _edit_folder(args: dict, dossier_id: str, action: str) -> dict:
    folder_id = (args.get("folder_id") or "").strip()
    folders = _read_tree(dossier_id)
    existing = next((f for f in folders if f.get("id") == folder_id), None)
    if existing is None:
        raise ToolArgumentError(_FOLDER_NOT_FOUND)
    if folder_model.is_system_folder(existing, folders):
        # The model's rule, repeated so the refusal comes before any etag
        # talk: a system folder is the application's, whatever the version.
        raise ToolArgumentError(
            folder_model.SYSTEM_FOLDER_LOCKED.format(
                name=existing.get("name") or "")
            + " Rien n'a été modifié."
        )
    if action == "rename":
        name = (args.get("name") or "").strip()
        if (existing.get("name") or "") == name:
            return _folder_payload(
                "rename", "unchanged", existing,
                _folder_path(folders, existing), changed=[],
                warnings=["Ce dossier porte déjà ce nom : rien n'a été "
                          "modifié."],
            )
        expected = _expected_etag(
            args, existing, tool="manage_folder", subject=_FOLDER_SUBJECT)
        folder, errors, _changed = folder_model.rename_folder(
            dossier_id, folder_id, name, expected_etag=expected)
        field = "name"
    else:
        parent = (args.get("parent_folder_id") or "").strip() or None
        if (existing.get("parent_folder_id") or None) == parent:
            return _folder_payload(
                "move", "unchanged", existing,
                _folder_path(folders, existing), changed=[],
                warnings=["Ce dossier est déjà à cet emplacement : rien n'a "
                          "été modifié."],
            )
        expected = _expected_etag(
            args, existing, tool="manage_folder", subject=_FOLDER_SUBJECT)
        folder, errors, _changed = folder_model.move_folder(
            dossier_id, folder_id, parent, expected_etag=expected)
        field = "parent_folder_id"
    _raise_if_stale(
        errors, tool="manage_folder", subject=_FOLDER_SUBJECT,
        reread=lambda: folder_model.get_folder(dossier_id, folder_id),
    )
    if errors:
        raise ToolArgumentError(" ".join(errors) + " Rien n'a été modifié.")
    outcome = "renamed" if action == "rename" else "moved"
    return _folder_payload(
        action, outcome, folder, _folder_path(folders, folder),
        changed=[field],
    )


# ── fill_gabarit / create_document (WRITE) — lot 2A, step T8 ───────────
#
# The first connector writes that ADD A FILE to a dossier — always a NEW
# document, never a change to a stored one (the « document » NEVER): a
# gabarit filled on the dossier, Markdown printed on the ACTIVE note-print
# template, or a GCS-side copy of a stored .docx within its OWN dossier.
# The bytes are built by the fill engine or copied by GCS; nothing is
# uploaded from the caller. Documents are not DAV-exposed: no CTag.
#
# Order in every path: every refusal a caller can trip (the arguments, the
# template, the slots, the values, the folder, the Storage identity) comes
# BEFORE the first write, so a refused call writes nothing — the « Projets »
# folder included. Two failures come later, after « Projets » was ensured:
# the save itself failing, and a copy's source object found missing at the
# model's reload. Those leave only « Projets », created on first use — an
# IDEMPOTENT write a retry reproduces (models/provenance), so the call stays
# a refusal a retry may repeat. The save is the commit point (the models note it);
# nothing after it may refuse. Refusals name the field, never quote what
# was sent, and log the fill's machine reason as `generation_failed`
# (log_template_event), beside the endpoint's `mcp_write_refused`. One save
# failure is NOT a refusal a retry may repeat (the « incertain » lot,
# 2026-11-06): the model could not read back whether the document's record
# landed (`save_uncertain`, the model's WRITE_OUTCOME_UNCERTAIN_ERROR for a
# copy) — the document MAY be filed, so `_uncertain_generation` raises with
# keep_claim and the same-key retry is refused instead of filing it twice.

_GENERATED_BY = "par Claude (connecteur)"
_NOTHING_GENERATED = "Rien n'a été généré."
_NOTHING_CREATED = "Rien n'a été créé."
_GABARIT_FLOWS_FR = {
    "note_honoraires": (
        "se remplit depuis la facture — utilisez create_document (source "
        "« invoice_note », avec invoice_id), ou « Note d'honoraires "
        "(Word) » dans l'application"
    ),
    "note": (
        "imprime une note, dans l'application — pour mettre en forme un "
        "texte, utilisez create_document (source « markdown »)"
    ),
    # Lot 3d: the credit note of a write-off — the application's button
    # alone, no tool generates it.
    "note_credit": (
        "se remplit depuis une radiation de la facture — « Générer la note "
        "de crédit », sur la fiche de la facture, dans l'application "
        "seulement"
    ),
    "avis_interets": (
        "se remplit depuis un avis d'intérêts de la facture — « Générer l'avis "
        "d'intérêts », sur la fiche de la facture, dans l'application seulement"
    ),
    # Bibliothèque (2026-11-11): a contract model is never filled.
    "modele": "est un modèle, que l'avocat télécharge et adapte dans Word",
}
_STORAGE_UNAVAILABLE = (
    "L'identité de stockage du cabinet n'a pas pu être établie : rien n'a "
    "été écrit. Réessayez dans un instant."
)
# A plain bloc paragraph opening on a number the gabarit's own Word
# numbering would double. Anchored, fixed classes — linear (CWE-1333).
_SELF_NUMBERED_RE = re.compile(r"\s*\d{1,4}[.)]\s")
_NIVEAU_LABELS_FR = {
    0: "Public", 1: "Confidentiel", 2: "Privilégié", 3: "Secret professionnel",
}
# The note.* fields a Markdown document has no value for — printed empty.
_NOTE_FIELDS_WITHOUT_VALUE = ("note.categorie", "note.date_maj")


def _log_generation(event: str, source: str, **fields: Any) -> None:
    """A generation line — ids only when id-shaped, never a value; it must
    never raise (after the commit, a raise would report a saved document
    as a failure)."""
    try:
        from utils.logging_setup import log_template_event

        clean = {k: v for k, v in fields.items() if v is not None}
        for key in ("template_id", "dossier_id", "saved_document_id",
                    "source_document_id"):
            if key in clean:
                clean[key] = loggable_id(clean[key])
                if clean[key] is None:
                    del clean[key]
        log_template_event(event, source=source, **clean)
    except Exception:
        from utils.logging_setup import log_unexpected

        log_unexpected("mcp generation logging failed")


def _generation_refused(
    exc: "gabarit_writer.GenerationRefused", *, source: str,
    template_id: str = "", dossier_id: str = "",
) -> ToolArgumentError:
    """A service refusal, logged under its machine reason and phrased for a
    surface without a window."""
    _log_generation("generation_failed", source, reason=exc.reason,
                    template_id=template_id, dossier_id=dossier_id)
    if exc.reason == "save_uncertain":
        return _uncertain_generation()
    if exc.reason in ("dossier_not_found", "slot_foreign", "slot_unknown",
                      "slot_ambiguous"):
        return _gabarit_refusal(exc, dossier_id=dossier_id)
    message = exc.message
    if "Rien n'a été" not in message:
        message = f"{message} {_NOTHING_GENERATED}"
    return ToolArgumentError(message)


def _uncertain_generation() -> ToolArgumentError:
    """A generated document whose save's outcome is UNKNOWN
    (``save_uncertain``): it MAY be filed — never « Rien n'a été généré »,
    never a released claim, or the same-key retry the protocol prescribes
    would file a second document. Raised with ``keep_claim``, the re-read
    being ``list_documents``."""
    return _outcome_uncertain_refusal(reread="list_documents")


def _owner_uid(source: str, **log: Any) -> str:
    """The Storage identity a connector write files under — the authorized
    user's uid (``utils.storage_identity.owner_uid``), fail CLOSED, asked
    BEFORE anything is written."""
    try:
        return storage_identity.owner_uid()
    except storage_identity.StorageIdentityUnavailable:
        _log_generation("generation_failed", source,
                        reason="storage_user_unresolved", **log)
        raise ToolArgumentError(_STORAGE_UNAVAILABLE)


def _folder_row(folder: Optional[dict]) -> dict:
    if not folder:
        return {"id": None, "name": "", "system_role": ""}
    row = {
        "id": folder.get("id") or None,
        "name": str(folder.get("name") or ""),
        "system_role": str(folder.get("system_role") or ""),
    }
    path = _landed_folder_path(folder)
    if path is not None:
        row["path"] = path
    return row


def _landed_folder_path(folder: dict) -> Optional[str]:
    """« Parent / Enfant » of the folder a generated document landed in,
    computed from the folder alone and the default tree — NEVER a read (the
    document is saved by then; a path is not worth a new failure mode). A
    ROOT folder is its own name (a legacy « Projets » adopted in place). A
    system folder whose parent is its role's canonical parent at that
    parent's deterministic id is « Travaux / Projets », « Mandat /
    Factures »: a system folder neither renames nor moves, so that parent
    still bears its default name. Anything else — an ordinary sub-folder
    named by folder_id, a parent adopted at another id — is ``None``, and
    the optional key is omitted."""
    name = str(folder.get("name") or "")
    if not name:
        return None
    parent_id = folder.get("parent_folder_id") or None
    if parent_id is None:
        return name
    parent_role = folder_model.SYSTEM_FOLDER_PARENTS.get(
        str(folder.get("system_role") or ""), "")
    dossier_id = str(folder.get("dossier_id") or "")
    if not parent_role or not dossier_id:
        return None
    if parent_id != folder_model.system_folder_id(dossier_id, parent_role):
        return None
    return f"{folder_model.SYSTEM_FOLDER_NAMES[parent_role]} / {name}"


def _left_in_document(filled: bytes) -> Optional[list[str]]:
    """The placeholders still literal in *filled* — None when it cannot be
    re-read (never a refusal: the document is saved by then)."""
    try:
        return extract_placeholders(filled)
    except Exception:
        return None


def _clean_markdown_text(raw: Any, where: str) -> str:
    """Autolinks normalized, then REFUSED if anything else would not survive
    the tag stripper — the note writes' rule (``_clean_note_text``), for a
    text that goes through bleach on its way to Word."""
    text = _normalize_markdown(raw if isinstance(raw, str) else "")
    if TAG_RE.search(text):
        raise ToolArgumentError(
            f"{where} contient du texte entre chevrons, que la mise en forme "
            f"retirerait sans le dire. {_CHEVRON_ADVICE} {_NOTHING_GENERATED}"
        )
    return text


def _read_fillable_template(template_id: str, source: str) -> dict:
    """The gabarit to fill — read strictly, of kind « gabarit »."""
    if not template_id or "/" in template_id:
        _log_generation("generation_failed", source,
                        reason="template_not_found")
        raise ToolArgumentError(
            "`template_id` : aucun gabarit ne porte cet identifiant — "
            f"prenez-le dans list_templates. {_NOTHING_GENERATED}"
        )
    try:
        template = doc_template_model.get_template(template_id, strict=True)
    except doc_template_model.TemplateReadError:
        _log_generation("generation_failed", source,
                        reason="template_read_failed", template_id=template_id)
        raise ToolArgumentError(f"{TEMPLATE_READ_ERROR} {_NOTHING_GENERATED}")
    if template is None:
        _log_generation("generation_failed", source,
                        reason="template_not_found", template_id=template_id)
        raise ToolArgumentError(
            "`template_id` : aucun gabarit ne porte cet identifiant — "
            f"prenez-le dans list_templates. {_NOTHING_GENERATED}"
        )
    kind = template.get("kind") or "gabarit"
    if kind != "gabarit":
        _log_generation("generation_failed", source, reason="kind_refused",
                        template_id=template_id)
        raise ToolArgumentError(
            f"Ce gabarit {_GABARIT_FLOWS_FR.get(kind, 'a son propre flux')} : "
            "fill_gabarit ne remplit que les gabarits ordinaires. "
            f"{_NOTHING_GENERATED}"
        )
    return {**template, "placeholders": _template_placeholders(template)}


def _clean_bloc_entries(raw: Any) -> list[dict]:
    """The blocs as the service will judge them — a Markdown bloc's text
    normalized and chevron-checked first (the service owns the rest)."""
    if not isinstance(raw, list):
        raise ToolArgumentError("`blocs` doit être une liste.")
    cleaned = []
    for position, entry in enumerate(raw, start=1):
        entry = dict(entry) if isinstance(entry, dict) else {}
        if entry.get("markdown") and isinstance(entry.get("contenu"), str):
            entry["contenu"] = _clean_markdown_text(
                entry["contenu"], f"Le bloc n° {position}")
        cleaned.append(entry)
    return cleaned


def _bloc_warnings(fill: "gabarit_writer.ConnectorValues", blocs: list) -> list[str]:
    warnings: list[str] = []
    texts = {str(b.get("nom")): str(b.get("contenu") or "") for b in blocs}
    for name in fill.blocs_plain:
        text = texts.get(name, "").replace("\r\n", "\n")
        chunks = [c for c in text.split("\n\n") if c.strip()]
        if any(_SELF_NUMBERED_RE.match(c) for c in chunks):
            warnings.append(
                f"Le bloc « {name} » ouvre un paragraphe sur un numéro : si "
                "le gabarit numérote déjà ce bloc, les numéros seront "
                "doublés — envoyez les paragraphes sans numéro."
            )
        if "\n" in text and "\n\n" not in text:
            warnings.append(
                f"Le bloc « {name} » contient des retours de ligne simples : "
                "chacun devient une espace. Séparez les paragraphes par une "
                "LIGNE VIDE."
            )
    return warnings


# ── fill_gabarit (WRITE) ────────────────────────────────────────────────

def fill_gabarit(args: dict) -> dict:
    return run_write("fill_gabarit", args, lambda: _fill_gabarit_impl(args))


def _fill_gabarit_impl(args: dict) -> dict:
    source = "mcp_gabarit"
    template_id = str(args.get("template_id") or "").strip()
    dossier_id = str(args.get("dossier_id") or "").strip()
    if not dossier_id:
        # SPEC H.4 D2: there is nowhere to put the result — this connector
        # has no download path, and a document without a dossier is none.
        raise ToolArgumentError(
            "`dossier_id` est requis : le document est versé au dossier, "
            "dans « Projets » — ce connecteur n'a aucune voie de "
            "téléchargement. N'omettez pas dossier_id pour contourner une "
            f"autre erreur. {_NOTHING_GENERATED}"
        )
    template = _read_fillable_template(template_id, source)
    classification = classify_placeholders(template["placeholders"])
    try:
        # STRICT: a slot that is not on the dossier is refused — never the
        # web popup's silent swap for the first party — and a slot the
        # gabarit reads must be NAMED when the dossier offers several.
        slots = gabarit_service.resolve_slots(
            dossier_id,
            str(args.get("client_id") or ""),
            str(args.get("adverse_id") or ""),
            str(args.get("destinataire_id") or ""),
            required_slots=classification.slots_required,
            refuse_ambiguous=True,
        )
        # FAIL CLOSED on the parties' reads: this call files a document
        # nobody sees before it is saved, so a party record that did not
        # load must refuse — never print « [CHAMP MANQUANT] » in its place.
        gabarit_service.require_parties_read(slots)
    except gabarit_writer.GenerationRefused as exc:
        raise _generation_refused(exc, source=source, template_id=template_id,
                                  dossier_id=dossier_id)
    blocs = _clean_bloc_entries(args.get("blocs") or [])
    manuels = args.get("champs_manuels") or []
    if not isinstance(manuels, list):
        raise ToolArgumentError("`champs_manuels` doit être une liste.")
    # The auto values are the SERVER's, resolved on the slots — never a
    # value the caller supplied (SPEC H.4 D1).
    resolved = gabarit_service.resolve_auto_values(template, slots)
    try:
        fill = gabarit_writer.values_for_connector(
            template, resolved, blocs=blocs,
            manuels=[dict(m) if isinstance(m, dict) else {} for m in manuels])
    except gabarit_writer.GenerationRefused as exc:
        raise _generation_refused(exc, source=source, template_id=template_id,
                                  dossier_id=dossier_id)
    uid = _owner_uid(source, template_id=template_id, dossier_id=dossier_id)
    data = doc_template_model.template_file_bytes(template)
    if data is None:
        raise _generation_refused(
            gabarit_writer.GenerationRefused(
                "template_file_unavailable",
                "Le fichier du gabarit est introuvable — le juriste doit le "
                "téléverser de nouveau dans Gabarits."),
            source=source, template_id=template_id, dossier_id=dossier_id)
    try:
        filled, demoted = gabarit_writer.fill(
            data, fill.values, rich_values=fill.rich_values or None,
            template_id=template_id)
    except gabarit_writer.GenerationRefused as exc:
        raise _generation_refused(exc, source=source, template_id=template_id,
                                  dossier_id=dossier_id)

    today = _today_mtl()
    display, out_name = gabarit_writer.output_names(template, slots.dossier, today)
    try:
        doc, folder = gabarit_writer.save_generated(
            dossier=slots.dossier, filled=filled, uid=uid,
            display_name=display, filename=out_name,
            category=template.get("category") or "autre",
            genere_depuis=(
                f"{gabarit_writer.generated_from(template)} — "
                f"{_GENERATED_BY}, le {today.isoformat()}"),
            tags=("gabarit",),
        )
    except gabarit_writer.GenerationRefused as exc:
        raise _generation_refused(exc, source=source, template_id=template_id,
                                  dossier_id=dossier_id)

    # ── Committed: nothing below may refuse. ───────────────────────────
    left = _left_in_document(filled)
    demoted_blocs = [n for n in fill.blocs_markdown if n in demoted]
    supplied = set(fill.blocs_plain) | set(fill.blocs_markdown)
    left_list = list(left) if left is not None else list(fill.blocs_open)
    stuck = [n for n in left_list if n in supplied or n in fill.values]
    warnings = _bloc_warnings(fill, blocs)
    for name in demoted_blocs:
        warnings.append(
            f"Le bloc « {name} » n'a pas pu recevoir la mise en forme "
            "Markdown (son paragraphe dans le gabarit est partagé ou porte "
            "un saut de section) : il est imprimé en texte brut, symboles "
            "Markdown visibles."
        )
    if stuck:
        warnings.append(
            "Resté(s) tel(s) quel(s) dans le document, à compléter dans "
            f"Word : {_names_list(stuck)} — le champ est fragmenté par Word "
            "(voir validation_warnings du gabarit) ou placé en en-tête ou "
            "pied de page, où la mise en forme Markdown ne va pas."
        )
    if fill.auto_missing:
        warnings.append(
            "Données manquantes au dossier, imprimées « [CHAMP MANQUANT : …] » "
            f": {_names_list(fill.auto_missing)} — à signaler au juriste."
        )
    if fill.manual_missing:
        warnings.append(
            "Champs manuels sans valeur, imprimés « [À COMPLÉTER : …] » : "
            f"{_names_list(fill.manual_missing)}."
        )
    if left is None:
        warnings.append(
            "Le document produit n'a pas pu être relu pour lister ce qui "
            "reste à compléter : blocs_left_verbatim ne liste que les blocs "
            "non rédigés."
        )
    _log_generation(
        "document_generated", source, template_id=template_id,
        dossier_id=slots.dossier_id, saved_document_id=doc.get("id"),
        field_count=len(fill.values) + len(fill.rich_values),
        missing_count=len(fill.auto_missing) + len(fill.manual_missing),
        bloc_count=len(supplied), demoted_count=len(demoted_blocs),
    )
    return {
        "created": True,
        "entity_type": "document",
        "entity": _document_entity(doc),
        "document_id": doc.get("id", ""),
        "display_name": doc.get("display_name", "") or "",
        "folder": _folder_row(folder),
        "gabarit": {
            "id": template.get("id", "") or template_id,
            "name": template.get("name", "") or "",
            "version": int(template.get("version") or 1),
        },
        "fields": {
            "auto_resolved": len(fill.auto_resolved),
            "auto_missing": list(fill.auto_missing),
            "manual_missing": list(fill.manual_missing),
            "blocs_filled": [n for n in fill.blocs_plain + fill.blocs_markdown
                             if n not in demoted_blocs and n not in stuck],
            "blocs_demoted": demoted_blocs,
            "blocs_left_verbatim": left_list,
        },
        "warnings": warnings,
    }


def _names_list(names) -> str:
    return ", ".join(f"« {n} »" for n in names)


# ── create_document (WRITE) ─────────────────────────────────────────────

_CREATE_DOCUMENT_ARGS = {
    "markdown": ("dossier_id", "title", "markdown", "category",
                 "document_date", "folder_id"),
    "copy": ("document_id", "dossier_id", "display_name", "folder_id"),
    # Lot 3b: the invoice decides the dossier, and the note always lands in
    # « Factures », under « Mandat » (the service files it by the folder's
    # ROLE, « factures », since the default tree of 2026-09-30).
    "invoice_note": ("invoice_id", "regenerate"),
}
_CREATE_DOCUMENT_REQUIRED = {
    "markdown": ("dossier_id", "title", "markdown"),
    "copy": ("document_id",),
    "invoice_note": ("invoice_id",),
}
_CREATE_DOCUMENT_ALL = ("dossier_id", "title", "markdown", "category",
                        "document_date", "folder_id", "document_id",
                        "display_name", "invoice_id", "regenerate")
_NO_ACTIVE_NOTE_TEMPLATE = (
    "Aucun gabarit « Note (impression) » n'est désigné comme actif : le "
    "juriste doit en désigner un dans Gabarits (l'application ne retient "
    "jamais le plus récent à sa place). " + _NOTHING_CREATED
)


def create_document(args: dict) -> dict:
    return run_write("create_document", args,
                     lambda: _create_document_impl(args))


def _create_document_impl(args: dict) -> dict:
    source = args.get("source")
    if source not in _CREATE_DOCUMENT_ARGS:
        raise ToolArgumentError(
            "`source` doit valoir markdown, copy ou invoice_note.")
    stray = [k for k in _CREATE_DOCUMENT_ALL
             if k in args and k not in _CREATE_DOCUMENT_ARGS[source]]
    if stray:
        raise ToolArgumentError(
            f"Avec source « {source} », "
            + ", ".join(f"`{k}`" for k in stray)
            + f" ne s'applique pas : retirez-le. {_NOTHING_CREATED}"
        )
    missing = [k for k in _CREATE_DOCUMENT_REQUIRED[source] if k not in args]
    if missing:
        raise ToolArgumentError(
            f"Avec source « {source} », "
            + ", ".join(f"`{k}`" for k in missing) + " est requis."
        )
    if source == "markdown":
        return _create_markdown_document(args)
    if source == "invoice_note":
        return _invoice_note_document(args)
    return _copy_stored_document(args)


def _invoice_note_document(args: dict) -> dict:
    """The invoice's Word note d'honoraires — ``services/note_honoraires``,
    the ONE generation the web button runs too: the invoice and its lines
    read strictly, the template the lawyer DESIGNATED, the fingerprint of
    what the note prints (an identical note already filed is returned, not
    filed twice, unless *regenerate*), the Storage uid from the guard that
    never returns « unknown », « Factures » (under « Mandat ») by its role.
    Every refusal comes back before anything is written."""
    invoice_id = str(args.get("invoice_id") or "").strip()
    if not document_model.is_addressable_id(invoice_id):
        raise ToolArgumentError(f"{_INVOICE_NOT_FOUND} {_NOTHING_CREATED}")
    try:
        note = note_honoraires_service.generer_note_honoraires(
            invoice_id,
            regenerate=bool(args.get("regenerate")),
            generated_by=_GENERATED_BY,
        )
    except note_honoraires_service.NoteRefusee as refusal:
        if refusal.reason == "save_uncertain":
            raise _uncertain_generation()
        message = refusal.message
        if "Rien n'a été" not in message:
            message = f"{message} {_NOTHING_CREATED}"
        raise ToolArgumentError(message)

    # ── Committed (or reused): nothing below may refuse. ───────────────
    doc = note.document
    invoice = note.invoice or {}
    folder = note.folder
    if folder is None and doc.get("folder_id"):
        folder = folder_model.get_folder(
            doc.get("dossier_id") or "", doc["folder_id"]
        ) or {"id": doc["folder_id"]}
    template = note.template or {}
    warnings: list[str] = []
    if note.reused:
        warnings.append(
            "Une note identique à ce qu'elle imprimerait est déjà classée : "
            "elle est rendue, RIEN n'a été écrit (regenerate true en classe "
            "une nouvelle)."
        )
    if invoice.get("status") == "brouillon":
        warnings.append(
            "La facture est au brouillon : cette note est un PROJET, à ne "
            "pas remettre avant d'avoir marqué la facture envoyée."
        )
    return {
        # False on a REUSED note (review of lot 3b): nothing was created, and
        # a `created: true` beside `reused: true` claimed the opposite.
        "created": not note.reused,
        "source": "invoice_note",
        "reused": bool(note.reused),
        "invoice": {
            "id": invoice_id,
            "invoice_number": str(invoice.get("invoice_number") or ""),
            "status": str(invoice.get("status") or ""),
        },
        "entity_type": "document",
        "entity": _document_entity(doc),
        "folder": _folder_row(folder),
        "template": {
            "id": str(template.get("id") or ""),
            "name": str(template.get("name") or ""),
            "version": int(template.get("version") or 1),
        },
        "source_document_id": None,
        "protection": None,
        "warnings": warnings,
    }


def _target_folder(args: dict, dossier_id: str) -> Any:
    """Where the new document goes: « Projets » when folder_id is omitted
    (the service's PROJETS sentinel), the dossier root for "", else that
    folder of the dossier — read fail-CLOSED, before anything is written."""
    if "folder_id" not in args:
        return gabarit_writer.PROJETS
    target = str(args.get("folder_id") or "").strip()
    if not target:
        return None
    unknown = (
        "`folder_id` : ce dossier de classement n'existe pas dans ce "
        "dossier. Prenez son identifiant dans list_documents "
        "(include_folders) ; \"\" désigne la racine, et l'omettre, "
        f"« Projets ». {_NOTHING_CREATED}"
    )
    if not document_model.is_addressable_id(target):
        raise ToolArgumentError(unknown)
    try:
        folders = folder_model.list_dossier_folders(dossier_id)
    except Exception:
        raise ToolArgumentError(f"{FOLDER_READ_ERROR} {_NOTHING_CREATED}")
    folder = next((f for f in folders if f.get("id") == target), None)
    if folder is None:
        raise ToolArgumentError(unknown)
    return folder


def _clean_generated_text(raw: Any, field: str, limit: int, *,
                          markdown: bool) -> str:
    """A text Claude wrote for a generated document, as it will be FILLED —
    or a refusal: blank, over-long, « {{ »/« }} » (the engine would read
    them as a field), a character the engine strips in silence
    (``docx_fill._CONTROL_RE``), and for Markdown the chevrons the formatter
    would drop."""
    text = raw if isinstance(raw, str) else ""
    if not text.strip():
        raise ToolArgumentError(f"`{field}` est vide. {_NOTHING_CREATED}")
    # The length FIRST — measured on the text as it will be filled (the
    # Markdown with its autolinks normalized, the title trimmed).
    text = _normalize_markdown(text) if markdown else text.strip()
    if not markdown and ("\n" in text or "\r" in text):
        # A title is ONE line: the fill prints a newline as a space, and the
        # document's name would carry it as it is.
        raise ToolArgumentError(
            f"`{field}` tient sur une seule ligne : retirez les retours de "
            f"ligne. {_NOTHING_CREATED}"
        )
    if len(text.replace("\r\n", "\n")) > limit:
        raise ToolArgumentError(
            f"`{field}` dépasse {limit} caractères. {_NOTHING_CREATED}")
    if TAG_RE.search(text):
        # The Markdown goes through bleach, the title through the stored
        # display name's sanitizer: either would drop a « <…> » run in
        # silence.
        raise ToolArgumentError(
            f"`{field}` contient du texte entre chevrons, qui serait retiré "
            f"sans le dire. {_CHEVRON_ADVICE} {_NOTHING_CREATED}"
        )
    if "{{" in text or "}}" in text:
        raise ToolArgumentError(
            f"`{field}` contient « {{{{ » ou « }}}} » : le gabarit les lirait "
            "comme un champ à remplir et y imprimerait des données du "
            f"dossier. Retirez-les. {_NOTHING_CREATED}"
        )
    if _CONTROL_RE.search(text):
        raise ToolArgumentError(
            f"`{field}` contient un caractère invisible : "
            f"retirez-le. {_NOTHING_CREATED}"
        )
    if markdown:
        # Judged once FORMATTED too (review of T8): « \{\{ » and « &#123; »
        # carry no « {{ » here yet print one, which the engine's later
        # passes would fill with the dossier's data; and a text the
        # formatter refuses would be stored as raw Markdown under a message
        # blaming the template.
        problem = gabarit_service.markdown_problem(text)
        if problem == "unformattable":
            raise ToolArgumentError(
                f"`{field}` ne peut pas être mis en forme (imbrication de "
                "listes ou de citations trop profonde) : simplifiez-le. "
                f"{_NOTHING_CREATED}"
            )
        if problem:
            raise ToolArgumentError(
                f"`{field}` produirait « {{{{ » ou « }}}} » une fois mis en "
                "forme (une accolade échappée « \\{ » ou une entité "
                "« &#123; » donne une accolade) : le gabarit les lirait "
                "comme un champ à remplir et y imprimerait des données du "
                f"dossier. Retirez-les. {_NOTHING_CREATED}"
            )
    return text


def _create_markdown_document(args: dict) -> dict:
    source = "mcp_markdown"
    dossier_id, dossier = _resolve_write_dossier(args, required=True)
    title = _clean_generated_text(args.get("title"), "title",
                                  DOCUMENT_TITLE_MAX_CHARS, markdown=False)
    body = _clean_generated_text(args.get("markdown"), "markdown",
                                 MARKDOWN_DOCUMENT_MAX_CHARS, markdown=True)
    category = args.get("category")
    if category is not None and category not in document_model.CATEGORY_CHOICES:
        raise ToolArgumentError(
            "`category` : valeur hors vocabulaire. Valeurs admises : "
            + ", ".join(document_model.CATEGORY_CHOICES) + f". {_NOTHING_CREATED}"
        )
    document_date = _write_date(args, "document_date", required=False)
    folder = _target_folder(args, dossier_id)

    try:
        template = doc_template_model.get_active_template("note")
    except doc_template_model.TemplateReadError:
        _log_generation("generation_failed", source,
                        reason="template_read_failed", dossier_id=dossier_id)
        raise ToolArgumentError(
            "La désignation du gabarit « Note (impression) » n'a pas pu "
            f"être lue — réessayez dans un moment. {_NOTHING_CREATED}"
        )
    if template is None:
        _log_generation("generation_failed", source,
                        reason="no_note_print_template", dossier_id=dossier_id)
        raise ToolArgumentError(_NO_ACTIVE_NOTE_TEMPLATE)
    template_id = template.get("id", "")
    placeholders = _template_placeholders(template)
    if RICH_FIELD not in placeholders:
        _log_generation("generation_failed", source,
                        reason="note_field_missing", template_id=template_id,
                        dossier_id=dossier_id)
        raise ToolArgumentError(
            "Le gabarit « Note (impression) » actif ne porte pas "
            f"« {{{{{RICH_FIELD}}}}} » (écrit exactement ainsi) : il n'a "
            "nulle part où imprimer le texte. Le juriste doit l'y placer, "
            f"seul dans son paragraphe. {_NOTHING_CREATED}"
        )
    uid = _owner_uid(source, template_id=template_id, dossier_id=dossier_id)
    data = doc_template_model.template_file_bytes(template)
    if data is None:
        _log_generation("generation_failed", source,
                        reason="template_file_unavailable",
                        template_id=template_id, dossier_id=dossier_id)
        raise ToolArgumentError(
            "Le fichier du gabarit « Note (impression) » actif est "
            "introuvable — le juriste doit le téléverser de nouveau. "
            f"{_NOTHING_CREATED}"
        )

    today = _today_mtl()
    now = datetime.now(timezone.utc)
    note = {
        "title": title, "content": body, "category": "",
        "dossier_file_number": dossier.get("file_number", "") or "",
        "dossier_title": dossier.get("title", "") or "",
        "created_at": now, "updated_at": now,
    }
    ctx = build_note_context(note, dossier=dossier, firm=cabinet_dict(),
                             today=today)
    values = assemble_note_print_values(
        {**template, "placeholders": placeholders}, ctx)
    try:
        filled, demoted = gabarit_writer.fill(
            data, values, rich_values=ctx.rich_values, template_id=template_id)
    except gabarit_writer.GenerationRefused as exc:
        _log_generation("generation_failed", source, reason=exc.reason,
                        template_id=template_id, dossier_id=dossier_id)
        raise ToolArgumentError(f"{exc.message} {_NOTHING_CREATED}")
    if RICH_FIELD in demoted:
        # Refused rather than stored: a document full of raw Markdown sigils
        # is not the formatted text Claude would announce.
        _log_generation("generation_failed", source, reason="rich_demoted",
                        template_id=template_id, dossier_id=dossier_id)
        raise ToolArgumentError(
            "Le gabarit « Note (impression) » actif ne peut pas recevoir un "
            f"texte mis en forme : « {{{{{RICH_FIELD}}}}} » n'y est pas seul "
            "dans son paragraphe (ou ce paragraphe porte un saut de "
            "section). Le juriste doit corriger le gabarit. "
            f"{_NOTHING_CREATED}"
        )
    # The body must be IN the produced file (review of T8). The engine
    # formats `{{note.contenu}}` in the body only: placed in a header or
    # footer alone, or split by Word, it is neither formatted nor demoted —
    # it stays literal, and the document would have been stored WITHOUT the
    # text Claude wrote, reported « created ». Read back, never predicted.
    left = _left_in_document(filled)
    if left is None or RICH_FIELD in left:
        _log_generation("generation_failed", source, reason="rich_not_placed",
                        template_id=template_id, dossier_id=dossier_id)
        raise ToolArgumentError(
            "Le texte n'a pas pu être imprimé sur le gabarit « Note "
            f"(impression) » actif : « {{{{{RICH_FIELD}}}}} » doit figurer "
            "dans le CORPS du document, seul dans son paragraphe et tapé "
            "d'un seul trait (ni en en-tête, ni en pied de page). Le juriste "
            f"doit corriger le gabarit. {_NOTHING_CREATED}"
        )

    presumed = category is not None
    display, out_name = gabarit_writer.projet_names(dossier, title, today)
    try:
        doc, landed = gabarit_writer.save_generated(
            dossier=dossier, filled=filled, uid=uid,
            display_name=display, filename=out_name,
            category=(category if presumed
                      else template.get("category") or "autre"),
            category_source="mcp" if presumed else "juriste",
            genere_depuis=(
                f"Rédigé {_GENERATED_BY} le {today.isoformat()} — gabarit "
                f"« {template.get('name', '')} » "
                f"v{int(template.get('version') or 1)}"),
            document_date=document_date,
            folder=folder,
        )
    except gabarit_writer.GenerationRefused as exc:
        _log_generation("generation_failed", source, reason=exc.reason,
                        template_id=template_id, dossier_id=dossier_id)
        if exc.reason == "save_uncertain":
            raise _uncertain_generation()
        message = exc.message
        if "Rien n'a été" not in message:
            message = f"{message} {_NOTHING_CREATED}"
        raise ToolArgumentError(message)

    # ── Committed: nothing below may refuse. ───────────────────────────
    warnings: list[str] = []
    empty = [n for n in placeholders if n.lower() in _NOTE_FIELDS_WITHOUT_VALUE]
    if empty:
        warnings.append(
            f"Le gabarit imprime {_names_list(empty)} : un texte rédigé n'a "
            "ni catégorie de note ni date de modification — le champ sort "
            "vide."
        )
    if presumed:
        warnings.append(
            "La catégorie reste PRÉSUMÉE jusqu'à ce que le juriste la "
            "confirme dans l'application."
        )
    _log_generation(
        "document_generated", source, template_id=template_id,
        dossier_id=dossier_id, saved_document_id=doc.get("id"),
        field_count=len(values), content_chars=len(body),
    )
    return {
        "created": True,
        "source": "markdown",
        "reused": False,
        "invoice": None,
        "entity_type": "document",
        "entity": _document_entity(doc),
        "folder": _folder_row(landed),
        "template": {
            "id": template_id,
            "name": template.get("name", "") or "",
            "version": int(template.get("version") or 1),
        },
        "source_document_id": None,
        "protection": None,
        "warnings": warnings,
    }


def _copy_stored_document(args: dict) -> dict:
    source = "mcp_copy"
    document_id = str(args.get("document_id") or "").strip()
    not_found = (
        "`document_id` : document introuvable. Prenez son identifiant dans "
        f"list_documents. {_NOTHING_CREATED}"
    )
    if not document_model.is_addressable_id(document_id):
        raise ToolArgumentError(not_found)
    try:
        src = document_model.get_document_strict(document_id)
    except Exception:
        raise ToolArgumentError(
            f"Lecture du document impossible — réessayez. {_NOTHING_CREATED}")
    if src is None:
        raise ToolArgumentError(not_found)
    filename = str(src.get("filename") or "")
    if src.get("file_type") != _DOCX_MIME or not filename.lower().endswith(".docx"):
        raise ToolArgumentError(
            "Seul un document Word (.docx) se copie ici : celui-ci est d'un "
            f"autre format. {_NOTHING_CREATED}"
        )
    dossier_id = str(src.get("dossier_id") or "")
    asked = str(args.get("dossier_id") or "").strip()
    if asked and asked != dossier_id:
        # A copy never leaves its dossier: moving one client's privileged
        # file into another's is the leak the gabarit identifier scan
        # exists for — the model takes no target dossier at all.
        raise ToolArgumentError(
            "Une copie reste dans le dossier de son document : `dossier_id` "
            "désigne un autre dossier. Pour réutiliser ce document ailleurs, "
            "passez par un gabarit rempli pour l'autre dossier — jamais une "
            "copie, qui y emporterait les noms et les numéros du premier. "
            f"{_NOTHING_CREATED}"
        )
    if dossier_model.get_dossier(dossier_id) is None:
        raise ToolArgumentError(
            "Le dossier de ce document est introuvable ou illisible pour le "
            f"moment — réessayez. {_NOTHING_CREATED}"
        )
    display_name = None
    if "display_name" in args:
        display_name = _clean_entity_text(
            args.get("display_name") or "", "display_name",
            limit=document_model.DISPLAY_NAME_MAX)
        if not display_name:
            raise ToolArgumentError("« display_name » ne peut pas être vide.")
    folder = _target_folder(args, dossier_id)
    # The uid BEFORE « Projets » is touched: a copy that could not be filed
    # writes nothing at all.
    uid = _owner_uid(source, dossier_id=dossier_id,
                     source_document_id=document_id)
    if folder is gabarit_writer.PROJETS:
        try:
            folder = gabarit_writer.ensure_projets(dossier_id)
        except gabarit_writer.GenerationRefused as exc:
            _log_generation("generation_failed", source, reason=exc.reason,
                            dossier_id=dossier_id,
                            source_document_id=document_id)
            raise ToolArgumentError(f"{exc.message} {_NOTHING_CREATED}")
    today = _today_mtl()
    name = str(src.get("display_name") or filename)
    if TAG_RE.search(name):
        name = document_id
    copy, errors = document_model.copy_document(
        document_id, user_id=uid, folder_id=(folder or {}).get("id"),
        display_name=display_name,
        genere_depuis=(f"Copie de « {name[:200]} » — {_GENERATED_BY}, le "
                       f"{today.isoformat()}"),
    )
    if copy is None and concurrency.is_outcome_uncertain(errors):
        # The copy MAY be filed (a fresh id, its record unreadable after its
        # write failed): the claim is KEPT, or the same-key retry would file
        # a second copy.
        _log_generation("generation_failed", source, reason="save_uncertain",
                        dossier_id=dossier_id, source_document_id=document_id)
        raise _uncertain_generation()
    if errors or copy is None:
        _log_generation("generation_failed", source, reason="copy_refused",
                        dossier_id=dossier_id, source_document_id=document_id)
        raise ToolArgumentError(" ".join(errors) if errors else (
            f"La copie a échoué — réessayez. {_NOTHING_CREATED}"))

    # ── Committed: nothing below may refuse. ───────────────────────────
    seed = copy.get("analyse") or {}
    level = seed.get("niveau_protection")
    protection = None
    warnings: list[str] = []
    if isinstance(level, int) and not isinstance(level, bool):
        protection = {
            "niveau_protection": level,
            "label": _NIVEAU_LABELS_FR.get(level, ""),
            "privileges": list(seed.get("privileges") or []),
        }
        warnings.append(
            f"Le document source est protégé au niveau {level} "
            f"(« {_NIVEAU_LABELS_FR.get(level, '')} ») : la copie porte ce "
            "niveau, PRÉSUMÉ — repris de l'original, la copie n'est pas "
            "qualifiée, et il n'y a donc rien à « confirmer » tel quel : le "
            "juriste le vérifie en qualifiant la copie dans l'application "
            "(Modifier), et une analyse de la copie ne pourra que le "
            "maintenir ou le relever."
        )
    if copy.get("category_source") == "mcp":
        warnings.append(
            "La catégorie de la copie reste PRÉSUMÉE : sur l'original, elle "
            "n'était pas une détermination du juriste."
        )
    if (src.get("notes_internes") or "").strip():
        warnings.append(
            "Les notes internes du document source ne sont pas recopiées : "
            "elles portent sur l'original."
        )
    _log_generation(
        "document_generated", source, dossier_id=dossier_id,
        saved_document_id=copy.get("id"), source_document_id=document_id,
        protection_level=level if protection else None,
    )
    return {
        "created": True,
        "source": "copy",
        "reused": False,
        "invoice": None,
        "entity_type": "document",
        "entity": _document_entity(copy),
        "folder": _folder_row(folder),
        "template": None,
        "source_document_id": document_id,
        "protection": protection,
        "warnings": warnings,
    }


# ── begin_upload / finalize_upload (WRITE) — the upload ticket ──────────
#
# Plan D4, lot 2A T9. An OUTSIDE file reaches Athéna in two calls: the
# ticket binds everything first (destination, metadata, declared size and
# MD5) and hands back a write-only resumable-upload URI — the ONE capability
# a tool output carries (tests/test_mcp_framework_guards allowlists that
# single (tool, key) pair) — then the sandbox PUTs the bytes, and
# finalize_upload files them only if the stored object's OWN size and MD5
# are the declared ones (the leaked-URL defence). The URI is never stored:
# the persist hook below strips it from mcp_idempotency and a replay
# re-opens a session for the SAME still-open ticket (rehydrate).
#
# Every Storage verb on the staging object lives in models/upload_ticket —
# none here (the « document » and « delete » NEVERS sweep this module). The
# staging object is consumed when the ticket SETTLES (versé, refusé,
# expiré); a claim RELEASED for a retry (« not uploaded yet », a transient
# failure) keeps it — the ticket is still open and those bytes are what the
# retry files. The reserved ids make a stale claim safely reclaimable: a
# second finalizer lands on the SAME document or template, never a second.
# Documents and templates are not DAV-exposed: no CTag anywhere here.

_UPLOAD_DOCUMENT_ARGS = frozenset({
    "dossier_id", "folder_id", "category", "display_name", "document_date",
    "tags",
})
_UPLOAD_GABARIT_ARGS = frozenset({
    "template_mode", "dossier_id", "accept_residual", "scrub_properties",
    "aucun_dossier_source",
})
_UPLOAD_CREATE_ARGS = frozenset({"name", "category", "kind", "description"})
_UPLOAD_REPLACE_ARGS = frozenset({"template_id", "expected_version"})
# 2026-11-10 — a pièce justificative for an administration entry (the
# lawyer's request): the entry, and the receipt it replaces, if any.
_UPLOAD_RECEIPT_ARGS = frozenset({"tx_id", "replaces_receipt_md5"})
_PURPOSE_RECEIPT = upload_ticket_model.PURPOSE_PIECE_JUSTIFICATIVE
_UPLOAD_CONDITIONAL_ARGS = (
    _UPLOAD_DOCUMENT_ARGS | _UPLOAD_GABARIT_ARGS | _UPLOAD_CREATE_ARGS
    | _UPLOAD_REPLACE_ARGS | _UPLOAD_RECEIPT_ARGS
)
# What each purpose may name at begin_upload — the ONE table, so no purpose
# ever reads another's arguments (or falls into another's branch).
_UPLOAD_ALLOWED_ARGS = {
    upload_ticket_model.PURPOSE_DOCUMENT: _UPLOAD_DOCUMENT_ARGS,
    upload_ticket_model.PURPOSE_GABARIT: (
        _UPLOAD_GABARIT_ARGS | _UPLOAD_CREATE_ARGS | _UPLOAD_REPLACE_ARGS),
    _PURPOSE_RECEIPT: _UPLOAD_RECEIPT_ARGS,
}
_NOTHING_OPENED = "Rien n'a été ouvert."
# The echo of a DECLARED absence of source dossier (aucun_dossier_source) —
# at begin_upload and again at finalize_upload: the caller's word, never a
# check. Fixups of lot 2A.
_NO_SOURCE_WARNING = (
    "Aucun dossier source, par déclaration (aucun_dossier_source) : les "
    "noms, numéros et adresses d'un dossier ne sont PAS contrôlés dans ce "
    "gabarit ni dans son nom. S'il vient en fait d'un dossier, n'allez pas "
    "plus loin : ouvrez un nouveau ticket qui nomme ce dossier."
)
_NOTHING_FILED = "Rien n'a été versé."
_NEW_TICKET = (
    "ouvrez un nouveau ticket (begin_upload, avec une NOUVELLE "
    "idempotency_key) et téléversez de nouveau"
)
# English, like the tool descriptions: the next steps, for the model.
_UPLOAD_INSTRUCTIONS = (
    "PUT the exact bytes to upload_url in ONE request from your code "
    "sandbox, with exactly these headers. Use the URL only inside that code "
    "— never repeat or show it to the user. Then call finalize_upload with "
    "this ticket_id before expires_at."
)
_UPLOAD_NOT_RECEIVED = (
    "Aucun fichier n'a encore été reçu pour ce ticket : faites le PUT des "
    "octets vers upload_url depuis votre bac à sable de code, puis rappelez "
    "finalize_upload. Le ticket reste ouvert jusqu'à son échéance "
    f"(expires_at). {_NOTHING_FILED}"
)
_UPLOAD_RETRY = (
    "Le versement n'a pas pu aboutir pour le moment (stockage ou registre "
    "momentanément indisponible) : rien n'a été versé, le fichier reçu est "
    "conservé et le ticket reste ouvert. Rappelez finalize_upload dans un "
    "instant."
)
# The « incertain » lot (2026-11-06): the outcome of this ticket's filing is
# UNKNOWN — the ingestion could not read back whether the record landed, or
# a RECLAIMED claim could not read what its predecessor produced. Never
# « rien n'a été versé », never a released claim: raised with keep_claim
# (``_upload_uncertain``), and the TICKET's claim is kept too, so it goes
# stale and is reclaimed whatever open_until says — the reclaim's
# _already_filed then answers the destination, or files the kept bytes,
# once, and never meets « expiré ». Worded as the protocol actually runs:
# the same key is refused (in flight, then « interrompu »), so the re-read
# comes after « interrompu », and only an absent document takes a NEW key
# on the SAME ticket — never a new ticket, which would file it twice.
_UPLOAD_UNCERTAIN = (
    "Issue INCERTAINE : le versement n'a pas pu être confirmé — le document "
    "a PEUT-ÊTRE été versé, sous l'identifiant {document_id}. Le fichier "
    "reçu est conservé et ce ticket reste réservé à ce versement : "
    "n'ouvrez PAS de nouveau ticket et ne téléversez pas ce fichier de "
    "nouveau. Réessayez d'abord avec la MÊME idempotency_key : elle est "
    "refusée tant que cet appel peut encore écrire, puis dite "
    "« interrompue ». Alors seulement, relisez list_documents (le dossier "
    "du ticket) : si le document {document_id} y figure, il est versé — ne "
    "refaites rien. Sinon, rappelez finalize_upload avec ce MÊME ticket_id "
    "et une NOUVELLE idempotency_key : le ticket ne verse son fichier "
    "qu'une fois."
)
_UPLOAD_TEMPLATE_UNCERTAIN = (
    "Issue INCERTAINE : une finalisation précédente de ce ticket a "
    "PEUT-ÊTRE déjà versé son gabarit, et ce qu'elle a produit n'a pas pu "
    "être lu. Le fichier reçu est conservé et ce ticket reste réservé à ce "
    "versement : n'ouvrez PAS de nouveau ticket. Réessayez d'abord avec la "
    "MÊME idempotency_key : elle est refusée tant que cet appel peut encore "
    "écrire, puis dite « interrompue ». Alors seulement, relisez "
    "list_templates : si le gabarit — ou sa nouvelle version — y figure, il "
    "est versé — ne refaites rien. Sinon, rappelez finalize_upload avec ce "
    "MÊME ticket_id et une NOUVELLE idempotency_key."
)
_UPLOAD_RECEIPT_UNCERTAIN = (
    "Issue INCERTAINE : la pièce justificative a PEUT-ÊTRE été jointe à "
    "l'écriture {tx_id}. Le fichier reçu est conservé et ce ticket reste "
    "réservé à ce versement : n'ouvrez PAS de nouveau ticket. Réessayez "
    "d'abord avec la MÊME idempotency_key : elle est refusée tant que cet "
    "appel peut encore écrire, puis dite « interrompue ». Alors seulement, "
    "relisez get_admin_ledger (le champ `receipt` de l'écriture) : si la "
    "pièce y est, elle est jointe — ne refaites rien. Sinon, rappelez "
    "finalize_upload avec ce MÊME ticket_id et une NOUVELLE idempotency_key."
)
_RECEIPT_ENTRY_UNREADABLE = (
    "L'écriture n'a pas pu être lue pour le moment — réessayez dans un "
    "instant."
)
_UPLOAD_DOSSIER_UNREADABLE = (
    "Le dossier lié à ce ticket est introuvable ou illisible pour le moment "
    f": {_NOTHING_FILED} Le fichier reçu est conservé et le ticket reste "
    "ouvert — rappelez finalize_upload dans un instant."
)
_UPLOAD_SIZE_MISMATCH = (
    "Le fichier reçu ne fait pas la taille déclarée à l'ouverture du ticket "
    f": il a été refusé et effacé. {_NOTHING_FILED} Recalculez la taille et "
    f"l'empreinte MD5 des octets exacts, puis {_NEW_TICKET}."
)
_UPLOAD_MD5_MISMATCH = (
    "Le fichier reçu n'a pas l'empreinte MD5 déclarée à l'ouverture du "
    f"ticket : il a été refusé et effacé. {_NOTHING_FILED} Recalculez "
    f"l'empreinte des octets exacts, puis {_NEW_TICKET}."
)
_UPLOAD_ALREADY_FILED_GONE = (
    "Ce ticket a déjà été versé, mais ce qu'il a produit n'existe plus "
    "(supprimé depuis dans l'application) : rien n'a été versé de nouveau."
)
# Where a residue was found, in the words of the application's user.
_PART_LABELS_FR = (
    ("word/document.xml", "corps"),
    ("word/header", "en-tête"),
    ("word/footer", "pied de page"),
    ("word/footnotes", "notes de bas de page"),
    ("word/endnotes", "notes de fin"),
    ("word/comments", "commentaires"),
    ("docProps/", "propriétés du document"),
    ("customXml/", "données liées"),
)
_RESIDUES_LISTED_MAX = 20


def _upload_log_fields(fields: dict) -> dict:
    """Ids only when id-shaped, counts and codes; never a URL, an MD5, a
    file name or an identifier found in a file."""
    clean: dict[str, Any] = {}
    for key, value in fields.items():
        if value is None:
            continue
        if key.endswith("_id"):
            value = loggable_id(value)
            if value is None:
                continue
        clean[key] = value
    return clean


def _log_upload_opened(**fields: Any) -> None:
    """``mcp_upload_opened`` — never raises (it follows the ticket's commit)."""
    try:
        from utils.logging_setup import log_mcp_event

        log_mcp_event("mcp_upload_opened", "success",
                      tool="begin_upload", **_upload_log_fields(fields))
    except Exception:
        from utils.logging_setup import log_unexpected

        log_unexpected("mcp upload logging failed", exc_info=False)


def _log_upload_finalized(outcome: str, **fields: Any) -> None:
    """``mcp_upload_finalized`` — a ticket settled. Never raises: after a
    filing, a raise would report a filed upload as a failure."""
    try:
        from utils.logging_setup import log_mcp_event

        log_mcp_event("mcp_upload_finalized", outcome,
                      tool="finalize_upload", **_upload_log_fields(fields))
    except Exception:
        from utils.logging_setup import log_unexpected

        log_unexpected("mcp upload logging failed", exc_info=False)


def _upload_uid() -> str:
    """The owner uid the staging object and the filed file live under —
    fail CLOSED, before anything is opened or filed."""
    try:
        return storage_identity.owner_uid()
    except storage_identity.StorageIdentityUnavailable:
        raise ToolArgumentError(_STORAGE_UNAVAILABLE, reason="upload_retry")


def _clean_upload_filename(raw: Any, purpose: str) -> str:
    name = raw.strip() if isinstance(raw, str) else ""
    if not name:
        raise ToolArgumentError(f"`filename` est requis. {_NOTHING_OPENED}")
    if "/" in name or "\\" in name or any(ord(c) < 32 for c in name):
        raise ToolArgumentError(
            "`filename` : ni barre oblique ni caractère de contrôle — le seul "
            f"nom du fichier, avec son extension. {_NOTHING_OPENED}"
        )
    if not _survives_storage(name, len(name) + 1):
        raise ToolArgumentError(
            f"`filename` contient du texte entre chevrons. {_CHEVRON_ADVICE} "
            f"{_NOTHING_OPENED}"
        )
    ext = name.rsplit(".", 1)[1].lower() if "." in name else ""
    if purpose == "gabarit" and ext != "docx":
        raise ToolArgumentError(
            "`filename` : un gabarit est un document Word (.docx). "
            f"{_NOTHING_OPENED}"
        )
    if purpose == "document" and f".{ext}" not in document_model.ALLOWED_EXTENSIONS:
        raise ToolArgumentError(
            "`filename` : ce type de fichier n'est pas accepté — "
            f"{document_model._ACCEPTED_FORMATS_LABEL}. {_NOTHING_OPENED}"
        )
    if (purpose == _PURPOSE_RECEIPT
            and f".{ext}" not in comptabilite_service.RECEIPT_EXTENSIONS):
        raise ToolArgumentError(
            f"`filename` : {comptabilite_service.RECEIPT_TYPE_REFUSED_FR} "
            f"{_NOTHING_OPENED}"
        )
    return name


# Each purpose's noun, with its article, in a size refusal.
_UPLOAD_NOUNS = {
    upload_ticket_model.PURPOSE_DOCUMENT: "un document",
    upload_ticket_model.PURPOSE_GABARIT: "un gabarit",
    _PURPOSE_RECEIPT: "une pièce justificative",
}


def _upload_cap(purpose: str) -> int:
    if purpose == "gabarit":
        return doc_template_model.MAX_TEMPLATE_SIZE
    if purpose == _PURPOSE_RECEIPT:
        return comptabilite_service.MAX_RECEIPT_SIZE
    return document_model.MAX_FILE_SIZE


def _clean_upload_size(raw: Any, purpose: str) -> int:
    cap = _upload_cap(purpose)
    noun = _UPLOAD_NOUNS.get(purpose, "un document")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ToolArgumentError(
            "`size_bytes` : la taille exacte en octets, un entier positif. "
            f"{_NOTHING_OPENED}"
        )
    if raw > cap:
        raise ToolArgumentError(
            "`size_bytes` : le fichier dépasse la taille maximale "
            f"({cap // (1024 * 1024)} Mo pour {noun}). {_NOTHING_OPENED}"
        )
    return raw


def _clean_upload_md5(raw: Any) -> str:
    """The declared MD5, canonical — base64 of 16 bytes, as GCS reports it."""
    text = raw.strip() if isinstance(raw, str) else ""
    digest = b""
    if len(text) == 24:
        try:
            digest = base64.b64decode(text, validate=True)
        except (binascii.Error, ValueError):
            digest = b""
    if len(digest) != 16:
        hint = ""
        if len(text) == 32 and all(c in "0123456789abcdefABCDEF" for c in text):
            hint = " Celle reçue est la forme HEXADÉCIMALE : convertissez-la."
        raise ToolArgumentError(
            "`md5_base64` : attendu la base64 (24 caractères) des 16 octets "
            "de l'empreinte MD5 des octets exacts — "
            "base64.b64encode(hashlib.md5(data).digest()) —, jamais sa "
            f"forme hexadécimale.{hint} {_NOTHING_OPENED}"
        )
    return base64.b64encode(digest).decode("ascii")


def _clean_accept_residual(raw: Any, nothing: str = _NOTHING_OPENED) -> list[str]:
    """The lawyer's accepted residues, cleaned — or a refusal ending on
    *nothing* (« Rien n'a été ouvert. » for a ticket; the T10 template
    tools pass their own)."""
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(v, str) for v in raw):
        raise ToolArgumentError(
            f"`accept_residual` doit être une liste de textes. {nothing}")
    if len(raw) > upload_ticket_model.MAX_LIST_ITEMS:
        raise ToolArgumentError(
            f"`accept_residual` : {upload_ticket_model.MAX_LIST_ITEMS} "
            f"identifiants au plus. {nothing}"
        )
    cleaned: list[str] = []
    for position, item in enumerate(raw, start=1):
        text = item.strip()
        where = f"`accept_residual` (n° {position})"
        if not text:
            raise ToolArgumentError(f"{where} est vide. {nothing}")
        if len(text) > 200 or not _survives_storage(text, 201):
            raise ToolArgumentError(
                f"{where} : 200 caractères au plus, sans chevrons. "
                f"{nothing}"
            )
        if text in cleaned:
            raise ToolArgumentError(
                f"{where} figure déjà dans la liste. {nothing}")
        cleaned.append(text)
    return cleaned


def _upload_dossier(args: dict) -> tuple[str, dict]:
    """The dossier a ticket names — resolved now, fail closed."""
    dossier_id = str(args.get("dossier_id") or "").strip()
    if not document_model.is_addressable_id(dossier_id):
        raise ToolArgumentError(
            "`dossier_id` : aucun dossier ne porte cet identifiant — prenez-le "
            f"dans list_dossiers. {_NOTHING_OPENED}"
        )
    return _resolve_write_dossier(args, required=True)


def _bound_document(args: dict) -> tuple[str, dict, list[str]]:
    """The dossier and the metadata a document ticket binds — each value
    judged NOW, exactly as the document model will, so the finalization
    never refuses what begin accepted (the bytes would be lost with it)."""
    if not str(args.get("dossier_id") or "").strip():
        raise ToolArgumentError(
            "`dossier_id` est requis : un document est versé dans un dossier. "
            f"{_NOTHING_OPENED}"
        )
    dossier_id, _dossier = _upload_dossier(args)
    metadata: dict[str, Any] = {}
    warnings: list[str] = []
    target = str(args.get("folder_id") or "").strip()
    if target:
        unknown = (
            "`folder_id` : ce dossier de classement n'existe pas dans ce "
            "dossier. Prenez son identifiant dans list_documents "
            f"(include_folders) ; \"\" ou omis = la racine. {_NOTHING_OPENED}"
        )
        if not document_model.is_addressable_id(target):
            raise ToolArgumentError(unknown)
        try:
            folders = folder_model.list_dossier_folders(dossier_id)
        except Exception:
            raise ToolArgumentError(
                f"{FOLDER_READ_ERROR} {_NOTHING_OPENED}", reason="upload_retry")
        if not any(f.get("id") == target for f in folders):
            raise ToolArgumentError(unknown)
        metadata["folder_id"] = target
    if "category" in args:
        category = args.get("category")
        if category not in document_model.CATEGORY_CHOICES:
            raise ToolArgumentError(
                "`category` : valeur hors vocabulaire. Valeurs admises : "
                + ", ".join(document_model.CATEGORY_CHOICES)
                + f". {_NOTHING_OPENED}"
            )
        metadata["category"] = category
    if "display_name" in args:
        name = _clean_entity_text(
            args.get("display_name") or "", "display_name",
            limit=document_model.DISPLAY_NAME_MAX)
        if not name:
            raise ToolArgumentError(
                f"« display_name » ne peut pas être vide. {_NOTHING_OPENED}")
        metadata["display_name"] = name
    document_date = _write_date(args, "document_date", required=False)
    if document_date is not None:
        metadata["document_date"] = document_date
    if "tags" in args:
        metadata["tags"] = _clean_document_tags(args.get("tags"))
    errors = document_model.record_metadata_errors(metadata)
    if errors:
        raise ToolArgumentError(f"{' '.join(errors)} {_NOTHING_OPENED}")
    return dossier_id, metadata, warnings


def _bound_replacement(args: dict, warnings: list[str]) -> dict:
    """The template a replacement names, at the version the caller read."""
    template_id = str(args.get("template_id") or "").strip()
    version = args.get("expected_version")
    if not template_id:
        raise ToolArgumentError(
            f"`template_id` est requis pour un remplacement. {_NOTHING_OPENED}")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ToolArgumentError(
            "`expected_version` est requis pour un remplacement : la version "
            f"du gabarit telle que lue (list_templates). {_NOTHING_OPENED}"
        )
    unknown = (
        "`template_id` : aucun gabarit ne porte cet identifiant — prenez-le "
        f"dans list_templates. {_NOTHING_OPENED}"
    )
    if not document_model.is_canonical_uuid4(template_id):
        raise ToolArgumentError(unknown)
    try:
        template = doc_template_model.get_template(template_id, strict=True)
    except doc_template_model.TemplateReadError:
        raise ToolArgumentError(
            f"{TEMPLATE_READ_ERROR} {_NOTHING_OPENED}", reason="upload_retry")
    if template is None:
        raise ToolArgumentError(unknown)
    stored = int(template.get("version") or 1)
    if stored != version:
        raise ToolArgumentError(
            f"Le gabarit est à la version {stored}, pas {version} : une autre "
            "version a été installée depuis votre lecture. Relisez-le "
            "(list_templates avec template_id), puis rouvrez avec la bonne "
            f"expected_version. {_NOTHING_OPENED}",
            reason="stale_etag",
        )
    if doc_template_model.is_active(template):
        kind = template.get("kind") or ""
        warnings.append(
            "Ce gabarit est le gabarit ACTIF des « "
            f"{doc_template_model.ACTIVE_KIND_NAMES.get(kind, kind)} » : le "
            "nouveau fichier s'imprimera sur chaque document de ce type. La "
            "version actuelle restera conservée et rétablissable dans "
            "l'application."
        )
    return {"template_id": template_id, "expected_version": version}


def _bound_creation(args: dict, warnings: list[str]) -> dict:
    """A new template's metadata — refused rather than altered."""
    name = _clean_entity_text(args.get("name") or "", "name",
                              limit=doc_template_model.NAME_MAX)
    if not name:
        raise ToolArgumentError(
            f"`name` est requis pour un nouveau gabarit. {_NOTHING_OPENED}")
    description = _clean_entity_text(
        args.get("description") or "", "description",
        limit=doc_template_model.DESCRIPTION_MAX)
    category = args.get("category") or "autre"
    if category not in doc_template_model.VALID_CATEGORIES:
        raise ToolArgumentError(
            "`category` : un gabarit est « procédure », « correspondance » ou "
            f"« autre ». {_NOTHING_OPENED}"
        )
    kind = args.get("kind") or "gabarit"
    if kind not in doc_template_model.VALID_KINDS:
        raise ToolArgumentError(
            f"`kind` : valeur hors vocabulaire. {_NOTHING_OPENED}")
    if kind in doc_template_model.SPECIAL_KINDS:
        warnings.append(
            "Ce gabarit de type « "
            f"{doc_template_model.KIND_LABELS.get(kind, kind)} » sera créé NON "
            "actif : seul le juriste désigne le gabarit actif, dans "
            "l'application (Gabarits)."
        )
    return {"name": name, "description": description, "category": category,
            "kind": kind}


def _check_template_name(dossier: dict, name: str, accept: list[str],
                         warnings: list[str]) -> None:
    """A new template's NAME, against the source dossier's identifiers —
    refused at the OPENING, fail CLOSED (review of T9).

    The file scan reads the package only, yet the name prints into the
    name of every document generated from the template, for every future
    client (« REF - date - Projet {name} », models.document
    .projet_document_name) — and it is the neutral FILE name too. A name
    Claude took from the source file (« Mise en demeure Tremblay ») was the
    one leak the scan let through. Judged now, when nothing is opened yet:
    at finalize the refusal would cost the uploaded bytes. The refusal
    names the identifiers — the dossier's own data, as the file scan's
    does — never the name the caller sent."""
    try:
        identifiers = identifiers_service.dossier_identifiers(dossier)
    except identifiers_service.IdentifiersUnavailable:
        raise ToolArgumentError(
            "Le contrôle des identifiants n'a pas pu lire toutes les parties "
            f"du dossier source. {_NOTHING_OPENED} Réessayez dans un instant.",
            reason="upload_retry",
        )
    try:
        found = text_residues(name, identifiers, accept=accept)
    except LeakScanError as exc:
        raise ToolArgumentError(f"{exc.message} {_NOTHING_OPENED}",
                                reason="upload_residue")
    if found.residues:
        listed = "; ".join(
            f"« {r} »" for r in found.residues[:_RESIDUES_LISTED_MAX])
        more = len(found.residues) - _RESIDUES_LISTED_MAX
        tail = f" — et {more} autre(s)" if more > 0 else ""
        raise ToolArgumentError(
            "Le nom du gabarit (`name`) nomme encore le dossier dont il est "
            f"tiré : {listed}{tail}. Ce nom s'imprimerait dans le nom de "
            "chaque document tiré de ce gabarit, pour tout le cabinet. "
            "Donnez-lui un nom neutre — ou, SEULEMENT si le juriste accepte "
            "chacun d'eux, listez-les, tels qu'écrits ici, dans "
            f"accept_residual. {_NOTHING_OPENED}",
            reason="upload_residue",
        )
    if found.accepted:
        warnings.append(
            f"{len(found.accepted)} identifiant(s) du dossier source restent "
            "dans le NOM du gabarit, acceptés : ils s'imprimeront dans le nom "
            "de chaque document tiré de ce gabarit."
        )


def _bound_template(args: dict) -> tuple[str, dict, list[str]]:
    """The source dossier (optional) and the template parameters a gabarit
    ticket binds — judged now, as the template model will."""
    mode = args.get("template_mode")
    if mode not in ("create", "replace"):
        raise ToolArgumentError(
            "`template_mode` est requis pour un gabarit : « create » (un "
            "nouveau gabarit) ou « replace » (un nouveau fichier pour un "
            f"gabarit existant). {_NOTHING_OPENED}"
        )
    foreign = (_UPLOAD_REPLACE_ARGS if mode == "create"
               else _UPLOAD_CREATE_ARGS)
    stray = sorted(k for k in foreign if k in args)
    if stray:
        raise ToolArgumentError(
            f"Avec template_mode « {mode} », "
            + ", ".join(f"`{k}`" for k in stray)
            + " ne s'applique pas : retirez-le"
            + (" (un remplacement de fichier ne change pas les métadonnées du "
               "gabarit)" if mode == "replace" else "")
            + f". {_NOTHING_OPENED}"
        )
    warnings: list[str] = []
    dossier_id = ""
    dossier: dict = {}
    # Fixups of lot 2A: the source dossier is named, or its absence is
    # DECLARED — the scan is never skipped because an argument was simply
    # left out (it used to be, silently, even when the ticket replaced the
    # file of the ACTIVE note-d'honoraires template).
    named = bool(str(args.get("dossier_id") or "").strip())
    no_source = args.get("aucun_dossier_source", False)
    if not isinstance(no_source, bool):
        raise ToolArgumentError(
            f"`aucun_dossier_source` est vrai ou faux. {_NOTHING_OPENED}")
    if named and no_source:
        raise ToolArgumentError(
            "`dossier_id` et `aucun_dossier_source` se contredisent : nommez "
            "le dossier dont le fichier est tiré, OU déclarez qu'il n'en "
            f"vient d'aucun. {_NOTHING_OPENED}"
        )
    if not named and not no_source:
        raise ToolArgumentError(
            "Pour un gabarit, nommez le dossier dont le fichier est tiré "
            "(`dossier_id` — ses parties, numéros et adresses y seront "
            "cherchés et refusés), ou, SEULEMENT si le fichier ne vient "
            "d'aucun dossier, déclarez-le : `aucun_dossier_source: true` — "
            "rien ne sera alors contrôlé. Dans le doute, demandez au "
            f"juriste. {_NOTHING_OPENED}"
        )
    if named:
        dossier_id, dossier = _upload_dossier(args)
    accept = _clean_accept_residual(args.get("accept_residual"))
    if accept and not dossier_id:
        raise ToolArgumentError(
            "`accept_residual` n'a de sens qu'avec le dossier dont le fichier "
            f"est tiré (dossier_id). {_NOTHING_OPENED}"
        )
    scrub = args.get("scrub_properties", False)
    if not isinstance(scrub, bool):
        raise ToolArgumentError(
            f"`scrub_properties` est vrai ou faux. {_NOTHING_OPENED}")
    params: dict[str, Any] = {"mode": mode, "accept_residual": accept,
                              "scrub_properties": scrub,
                              "aucun_dossier_source": no_source}
    if mode == "create":
        params.update(_bound_creation(args, warnings))
        if dossier_id:
            _check_template_name(dossier, params["name"], accept, warnings)
    else:
        params.update(_bound_replacement(args, warnings))
    if no_source:
        warnings.append(_NO_SOURCE_WARNING)
    return dossier_id, params, warnings


def _bound_receipt(args: dict) -> tuple[str, dict, list[str]]:
    """The entry a pièce-justificative ticket names, read STRICTLY now, and
    the precondition the ticket binds: the entry's receipt AS READ (path,
    stored MD5 — both "" when it carries none). The caller states the
    receipt it replaces, ``replaces_receipt_md5`` — the target state, never
    a toggle: absent, the entry must carry no receipt; given, it must be the
    entry's current one (for a receipt attached before ``receipt_md5``
    existed, its object's own MD5, read now). The attach's transaction
    re-checks what is bound (models/admin_ledger.attach_uploaded_receipt)."""
    tx_id = str(args.get("tx_id") or "").strip()
    if not document_model.is_addressable_id(tx_id):
        raise ToolArgumentError(
            "`tx_id` est requis : l'écriture d'administration à laquelle "
            "joindre la pièce — prenez son identifiant dans get_admin_ledger. "
            f"{_NOTHING_OPENED}"
        )
    try:
        entry = comptabilite_service.lire_ecriture("admin", tx_id)
    except Exception:
        log_unexpected("mcp upload: receipt entry unreadable", exc_info=False)
        raise ToolArgumentError(f"{_RECEIPT_ENTRY_UNREADABLE} {_NOTHING_OPENED}",
                                reason="upload_retry")
    if entry is None:
        raise ToolArgumentError(
            f"Aucune écriture d'administration ne porte l'identifiant {tx_id} "
            f"— prenez-le dans get_admin_ledger. {_NOTHING_OPENED}"
        )
    entry.setdefault("id", tx_id)
    path = str(entry.get("receipt_storage_path") or "")
    stored_md5 = str(entry.get("receipt_md5") or "")
    replaces = args.get("replaces_receipt_md5")
    warnings: list[str] = []
    if not path:
        if replaces:
            raise ToolArgumentError(
                "Cette écriture ne porte aucune pièce justificative : retirez "
                f"`replaces_receipt_md5`. {_NOTHING_OPENED}"
            )
    else:
        if not replaces:
            raise ToolArgumentError(
                "Cette écriture porte déjà une pièce justificative (« "
                f"{entry.get('receipt_filename') or 'sans nom'} »). Pour la "
                "REMPLACER — l'ancienne reste conservée —, passez "
                "`replaces_receipt_md5` : son `md5_base64` (champ `receipt` "
                f"de get_admin_ledger). {_NOTHING_OPENED}"
            )
        current = stored_md5
        if not current:
            try:
                current = comptabilite_service.md5_piece(entry)
            except Exception:
                log_unexpected("mcp upload: receipt object unreadable",
                               exc_info=False)
                raise ToolArgumentError(
                    f"{_RECEIPT_ENTRY_UNREADABLE} {_NOTHING_OPENED}",
                    reason="upload_retry")
        if not isinstance(replaces, str) or not current or not hmac.compare_digest(
                replaces, current):
            raise ToolArgumentError(
                "La pièce justificative de cette écriture n'est plus celle que "
                "nomme `replaces_receipt_md5` : relisez get_admin_ledger, puis "
                f"recommencez. {_NOTHING_OPENED}",
                reason="stale_etag",
            )
        warnings.append(
            "La pièce justificative actuelle sera remplacée ; son fichier reste "
            "conservé — rien n'est effacé."
        )
    # A standing dépense of a dossier gets a COPY in « Mandat › Déboursés »,
    # as the web's finalizer files one (services/pieces_justificatives) —
    # judged by the service's ONE rule on the entry as it will stand, the
    # receipt this ticket brings attached.
    if pieces_service.admissible({**entry, "receipt_storage_path": "à venir"}):
        warnings.append(
            "Une copie sera versée au dossier "
            f"{entry.get('dossier_file_number') or entry.get('dossier_id')}, "
            "sous « Mandat › Déboursés »."
        )
    return tx_id, {"expected_path": path, "expected_md5": stored_md5}, warnings


def _begin_upload_payload(ticket: dict, url: str, warnings: list[str]) -> dict:
    size = int(ticket.get("declared_size") or 0)
    return {
        "opened": True,
        "entity_type": "upload_ticket",
        "entity": {"id": ticket.get("id", ""),
                   "dossier_id": ticket.get("dossier_id") or ""},
        "ticket_id": ticket.get("id", ""),
        "purpose": ticket.get("purpose", ""),
        "upload_url": url,
        "method": "PUT",
        "headers": {
            "Content-Type": upload_ticket_model.content_type_for(ticket),
            "Content-Length": str(size),
        },
        "max_bytes": size,
        "expires_at": iso_mtl(_as_utc(ticket.get("open_until"))) or "",
        "instructions": _UPLOAD_INSTRUCTIONS,
        "warnings": warnings,
    }


def begin_upload(args: dict) -> dict:
    return run_write("begin_upload", args, lambda: _begin_upload_impl(args))


def _begin_upload_impl(args: dict) -> dict:
    purpose = args.get("purpose")
    if purpose not in _UPLOAD_ALLOWED_ARGS:
        raise ToolArgumentError(
            "`purpose` doit valoir document, gabarit ou piece_justificative. "
            f"{_NOTHING_OPENED}")
    allowed = _UPLOAD_ALLOWED_ARGS[purpose]
    stray = sorted(k for k in _UPLOAD_CONDITIONAL_ARGS
                   if k in args and k not in allowed)
    if stray:
        raise ToolArgumentError(
            f"Avec purpose « {purpose} », "
            + ", ".join(f"`{k}`" for k in stray)
            + f" ne s'applique pas : retirez-le. {_NOTHING_OPENED}"
        )
    filename = _clean_upload_filename(args.get("filename"), purpose)
    size = _clean_upload_size(args.get("size_bytes"), purpose)
    md5 = _clean_upload_md5(args.get("md5_base64"))
    data: dict[str, Any] = {
        "purpose": purpose, "filename": filename,
        "declared_size": size, "declared_md5_b64": md5,
    }
    if purpose == "document":
        dossier_id, metadata, warnings = _bound_document(args)
        data.update({"dossier_id": dossier_id, "bound_metadata": metadata})
        if metadata.get("category"):
            warnings.append(
                "La catégorie sera PRÉSUMÉE jusqu'à ce que le juriste la "
                "confirme dans l'application."
            )
    elif purpose == "gabarit":
        dossier_id, params, warnings = _bound_template(args)
        data.update({"dossier_id": dossier_id, "template_params": params})
    else:                       # _PURPOSE_RECEIPT: the table admits no other
        tx_id, receipt_params, warnings = _bound_receipt(args)
        data.update({"transaction_id": tx_id, "receipt_params": receipt_params})
    uid = _upload_uid()
    ticket, url, errors = upload_ticket_model.open_ticket(data, user_id=uid)
    if ticket is None or url is None:
        if set(errors) & set(upload_ticket_model.RETRYABLE_OPEN_ERRORS):
            raise ToolArgumentError(" ".join(errors), reason="upload_retry")
        raise ToolArgumentError(f"{' '.join(errors)} {_NOTHING_OPENED}")

    # ── Committed (the ticket): nothing below may refuse. ──────────────
    params = ticket.get("template_params") or {}
    receipt = ticket.get("receipt_params") or {}
    _log_upload_opened(
        ticket_id=ticket.get("id"), purpose=purpose, size_bytes=size,
        ext=ticket.get("ext") or "", dossier_id=ticket.get("dossier_id"),
        template_mode=params.get("mode"),
        transaction_id=ticket.get("transaction_id") or None,
        replaces=(bool(receipt.get("expected_path"))
                  if purpose == _PURPOSE_RECEIPT else None),
    )
    return _begin_upload_payload(ticket, url, warnings)


def _persist_begin_upload(payload: dict) -> dict:
    """What mcp_idempotency may keep of a begin_upload result: everything
    but the capability. The caller still received the full payload."""
    return {k: v for k, v in payload.items() if k != "upload_url"}


def _rehydrate_begin_upload(stored: dict) -> dict:
    """A replayed begin_upload: a FRESH session for the SAME ticket while it
    is still open — refused once it is settled or past its hour (refused,
    expired: the message names a NEW idempotency_key, since the same key
    would replay the same closed ticket for 24 h), and refused when its
    bytes already arrived (a new session on the create-only object could
    only fail).

    Review of T9: a ticket already FILED, or held by a finalization, is
    never « open a new one » — that is how the same file would be filed
    twice. Filed → finalize_upload returns its result; held → wait, then
    retry (the claim is released « not received », or the ticket files)."""
    ticket_id = str(stored.get("ticket_id") or "")
    try:
        ticket, reason = upload_ticket_model.get_open_ticket(ticket_id)
    except upload_ticket_model.TicketStoreUnavailable as exc:
        raise ToolArgumentError(exc.message, reason="upload_store_unavailable")
    if reason == upload_ticket_model.REASON_FILED:
        raise ToolArgumentError(
            upload_ticket_model.message_for(reason),
            reason="upload_already_received",
        )
    if reason == upload_ticket_model.REASON_BUSY:
        raise ToolArgumentError(
            upload_ticket_model.message_for(reason), reason="upload_busy")
    if reason or ticket is None:
        raise ToolArgumentError(
            upload_ticket_model.message_for(reason or "introuvable"),
            reason="upload_ticket_closed",
        )
    if upload_ticket_model.staged_exists(ticket):
        raise ToolArgumentError(
            upload_ticket_model.ALREADY_RECEIVED_MESSAGE,
            reason="upload_already_received",
        )
    try:
        url = upload_ticket_model.open_session(ticket)
    except upload_ticket_model.UploadSessionUnavailable as exc:
        raise ToolArgumentError(
            upload_ticket_model.session_error_message(exc), reason="upload_retry"
        )
    return {**stored, "upload_url": url}


register_persistence_hooks(
    "begin_upload",
    persist=_persist_begin_upload,
    rehydrate=_rehydrate_begin_upload,
)


@dataclasses.dataclass(frozen=True)
class _UploadHolder:
    """This call's claim on a ticket.

    ``reclaimed`` — the claim was taken over from a STALE one
    (``upload_ticket.RECLAIMED``). Its predecessor may have filed before it
    died, or answered « incertain » (which keeps its claim), so until this
    call has READ the destination it cannot say « nothing was filed »: a
    failure there is uncertain, never a released claim
    (:func:`_upload_uncertain`). A first claim (``CLAIMED``) took a ticket
    that was ``en_attente``. For a DOCUMENT ticket no filing that may have
    landed leaves it so, since an uncertain ingestion no longer releases.

    Declared exception (« Honest outcomes »): a GABARIT ticket. Until the
    template model settles a commit that raised —
    ``doc_template.create_template``'s twin of the « incertain » lot, its
    own later lot; a replacement's ``update_template`` likewise —, an
    unknown template commit still answers ``upload_retry`` (« rien n'a été
    versé ») and RELEASES the claim (:func:`_template_write_failed`: the
    model's ``SAVE_ERROR`` and ``READ_ERROR`` are retryable). A first claim
    of a gabarit ticket may then follow a template that landed: within the
    hour, a claim that can read it finds it (:func:`_already_filed`); past
    the hour the ticket reads « expiré … ouvrez-en un nouveau » over it."""

    ticket: dict
    claim_id: str
    reclaimed: bool = False

    @property
    def ticket_id(self) -> str:
        return str(self.ticket.get("id") or "")

    @property
    def purpose(self) -> str:
        return str(self.ticket.get("purpose") or "")

    @property
    def params(self) -> dict:
        return dict(self.ticket.get("template_params") or {})


def _release_upload(holder: _UploadHolder) -> None:
    """Give the ticket back, bytes kept — a later finalize retries."""
    upload_ticket_model.release_ticket(holder.ticket_id,
                                       claim_id=holder.claim_id)


def _upload_uncertain(holder: _UploadHolder) -> ToolArgumentError:
    """The refusal of a finalization whose outcome is UNKNOWN (the
    « incertain » lot, 2026-11-06) — ``write_outcome_uncertain``, raised
    with ``keep_claim`` and NEVER after :func:`_release_upload`: the
    ticket's claim is kept, so it goes stale after ``STALE_CLAIM_AFTER`` and
    is RECLAIMED whatever open_until says — released, the ticket would read
    « expiré : rien n'a été versé, ouvrez-en un nouveau » past its hour,
    over a document that may be filed. The reclaim's :func:`_already_filed`
    settles it. The message names the ticket's reserved document id (an
    id, not a capability)."""
    if holder.purpose == "document":
        message = _UPLOAD_UNCERTAIN.format(document_id=str(
            holder.ticket.get("reserved_document_id") or ""))
    elif holder.purpose == _PURPOSE_RECEIPT:
        message = _UPLOAD_RECEIPT_UNCERTAIN.format(tx_id=str(
            holder.ticket.get("transaction_id") or ""))
    else:
        message = _UPLOAD_TEMPLATE_UNCERTAIN
    return ToolArgumentError(message, reason="write_outcome_uncertain",
                             keep_claim=True)


def _settle_refused(holder: _UploadHolder, reason: str) -> None:
    """Mark the ticket refusé for *reason* and consume its bytes — the
    caller then raises its own refusal. When the ticket cannot be marked
    (a store blip, a reclaim), the bytes are KEPT: the claim goes stale and
    a later finalize re-runs the same checks and refuses again, where a
    consumed object would read as « not uploaded yet »."""
    settled = upload_ticket_model.refuse_ticket(
        holder.ticket_id, claim_id=holder.claim_id, reason=reason)
    if settled:
        upload_ticket_model.discard_staging(holder.ticket)
    _log_upload_finalized("refused", ticket_id=holder.ticket_id,
                          purpose=holder.purpose, reason=reason,
                          settled=bool(settled))


def _complete_upload(holder: _UploadHolder, result: dict,
                     warnings: list[str]) -> None:
    """Close the ticket on what it produced, then consume its bytes.

    Called after the filing COMMITTED, so it never refuses: a ticket that
    cannot be closed keeps its bytes (a later finalize reclaims it and
    finds the reserved destination filed), and the answer says so."""
    done, _errors = upload_ticket_model.complete_ticket(
        holder.ticket_id, claim_id=holder.claim_id, result=result)
    if done is None:
        warnings.append(
            "Le fichier est versé, mais le ticket n'a pas pu être clos : ne "
            "le finalisez pas de nouveau — l'appel rendrait ce même résultat."
        )
        return
    upload_ticket_model.discard_staging(holder.ticket)


def _uploaded_document_payload(ticket: dict, doc: dict, *, already: bool,
                               warnings: list[str]) -> dict:
    return {
        "finalized": True,
        "purpose": "document",
        "ticket_id": ticket.get("id", ""),
        "entity_type": "document",
        "entity": _document_entity(doc),
        "file": {"size_bytes": int(doc.get("file_size") or 0),
                 "file_type": str(doc.get("file_type") or "")},
        "already_finalized": already,
        "warnings": warnings,
    }


def _replaced_version(ticket: dict, installed: int) -> Optional[int]:
    """replace: the version this ticket's file replaced (kept) — the bound
    expected_version when the ticket INSTALLED the next one; None for a
    creation, or when the file was identical (nothing installed).

    *installed* is the version THIS ticket produced — the ticket's stored
    result on a replay, never the template's current version: a later
    replacement (v3) must not erase what this ticket did (v1 → v2)."""
    params = ticket.get("template_params") or {}
    if params.get("mode") != "replace":
        return None
    expected = int(params.get("expected_version") or 0)
    if expected and int(installed or 0) == expected + 1:
        return expected
    return None


def _uploaded_template_payload(
    ticket: dict, template: dict, *, already: bool, leak_scan: Optional[dict],
    scrubbed: Optional[list[str]], replaced_version: Optional[int],
    warnings: list[str],
) -> dict:
    params = ticket.get("template_params") or {}
    return {
        "finalized": True,
        "purpose": "gabarit",
        "ticket_id": ticket.get("id", ""),
        "entity_type": "template",
        "entity": _template_row(template),
        "mode": params.get("mode") or "create",
        "replaced_version": replaced_version,
        "leak_scan": leak_scan,
        "scrubbed_properties": scrubbed,
        "already_finalized": already,
        "warnings": warnings,
    }


def _receipt_meta(e: dict) -> Optional[dict]:
    """An entry's pièce justificative as the connector reads it — never its
    storage path: name, type, size and MD5 (``None`` for a receipt attached
    before ``receipt_md5`` existed). ``None`` when there is none."""
    if not e.get("receipt_storage_path"):
        return None
    return {
        "filename": str(e.get("receipt_filename") or ""),
        "file_type": str(e.get("receipt_file_type") or ""),
        "size_bytes": int(e.get("receipt_file_size") or 0),
        "md5_base64": str(e.get("receipt_md5") or "") or None,
    }


def _receipt_ticket_suffix(ticket: dict) -> str:
    """The tail of the object a receipt ticket attaches —
    ``/pieces/{ticket_id}{ext}`` (models/admin_ledger.receipt_object_name),
    read without the uid."""
    return (f"/{comptabilite_service.RECEIPT_OBJECTS_SEGMENT}/"
            f"{ticket.get('id', '')}{ticket.get('ext', '')}")


def _receipt_landed(entry: dict, ticket: dict) -> bool:
    """This ticket's object is, or was, the entry's receipt: its current
    path, or the new path of a revision (a later replacement kept it)."""
    suffix = _receipt_ticket_suffix(ticket)
    if str(entry.get("receipt_storage_path") or "").endswith(suffix):
        return True
    for revision in entry.get("revisions") or []:
        change = (revision.get("changes") or {}).get("receipt_storage_path")
        if (isinstance(change, list) and len(change) == 2
                and str(change[1] or "").endswith(suffix)):
            return True
    return False


def _uploaded_receipt_payload(ticket: dict, entry: dict, *, already: bool,
                              copy: Optional[dict], warnings: list[str]) -> dict:
    """``file`` is THIS ticket's file (its declared size, its type);
    ``receipt`` the entry's current one — the same, unless a later
    replacement followed (a warning then says so)."""
    params = ticket.get("receipt_params") or {}
    ext = str(ticket.get("ext") or "")
    return {
        "finalized": True,
        "purpose": _PURPOSE_RECEIPT,
        "ticket_id": ticket.get("id", ""),
        "entity_type": "admin_transaction",
        "entity": _admin_register_row(entry),
        "mode": "replace" if params.get("expected_path") else "attach",
        "file": {"size_bytes": int(ticket.get("declared_size") or 0),
                 "file_type": comptabilite_service.RECEIPT_MIME_TYPES.get(ext, "")},
        "receipt": _receipt_meta(entry),
        "dossier_copy": copy,
        "already_finalized": already,
        "warnings": warnings,
    }


def _filed_answer(ticket: dict) -> dict:
    """The answer of a ticket ALREADY versé — rebuilt from its stored
    result and the record it names (structural idempotency: a repeat
    without an idempotency_key still gets it, and writes nothing)."""
    result = ticket.get("result") or {}
    if ticket.get("purpose") == _PURPOSE_RECEIPT:
        try:
            entry = comptabilite_service.lire_ecriture(
                "admin", str(result.get("transaction_id") or ""))
        except Exception:
            raise ToolArgumentError(
                f"{_RECEIPT_ENTRY_UNREADABLE} Rien n'a été joint de nouveau.",
                reason="upload_retry")
        if entry is None:
            raise ToolArgumentError(_UPLOAD_ALREADY_FILED_GONE)
        warnings: list[str] = []
        if not str(entry.get("receipt_storage_path") or "").endswith(
                _receipt_ticket_suffix(ticket)):
            warnings.append(
                "La pièce justificative de l'écriture a été remplacée depuis ; "
                "celle de ce ticket reste conservée.")
        return _uploaded_receipt_payload(ticket, entry, already=True,
                                         copy=None, warnings=warnings)
    if ticket.get("purpose") == "document":
        try:
            doc = document_model.get_document_strict(
                str(result.get("document_id") or ""))
        except Exception:
            raise ToolArgumentError(
                "Lecture du document versé impossible — réessayez. Rien n'a "
                "été versé de nouveau.", reason="upload_retry")
        if doc is None:
            raise ToolArgumentError(_UPLOAD_ALREADY_FILED_GONE)
        return _uploaded_document_payload(ticket, doc, already=True,
                                          warnings=[])
    try:
        template = doc_template_model.get_template(
            str(result.get("template_id") or ""), strict=True)
    except doc_template_model.TemplateReadError:
        raise ToolArgumentError(
            f"{TEMPLATE_READ_ERROR} Rien n'a été versé de nouveau.",
            reason="upload_retry")
    if template is None:
        raise ToolArgumentError(_UPLOAD_ALREADY_FILED_GONE)
    return _uploaded_template_payload(
        ticket, template, already=True, leak_scan=None, scrubbed=None,
        replaced_version=_replaced_version(ticket, int(result.get("version") or 0)),
        warnings=[])


def _replacement_landed(template: Optional[dict], expected: int,
                        digest: str) -> bool:
    """A replacement of THIS file already committed: the template moved to
    the next version, and that version IS these bytes."""
    if template is None or not digest:
        return False
    stored_sha = str(template.get("sha256") or "")
    return (int(template.get("version") or 1) == expected + 1
            and bool(stored_sha) and hmac.compare_digest(stored_sha, digest))


def _already_filed(holder: _UploadHolder) -> Optional[dict]:
    """The destination this ticket already produced — an interrupted
    finalization (it filed, then died before closing the ticket) — or
    ``None``. The reserved ids make the answer unambiguous: a document or a
    template stored under THIS ticket's reserved id is its own. A
    replacement has no id to reserve: it is recognised by the version it
    moved to and the SHA-256 its finalizer recorded before writing.
    Fail CLOSED: an unreadable destination refuses — guessing « not filed »
    could file twice. A FIRST claim releases it and says nothing was filed:
    true for a DOCUMENT ticket, which was ``en_attente`` and which no filing
    that may have landed leaves so. Not yet for a GABARIT ticket — the
    exception :class:`_UploadHolder` declares: until the template model
    settles a commit that raised (its own later lot), an unknown template
    commit releases the claim, so its first claim may follow a template
    that landed, and « rien n'a été versé » here can then be false. A
    RECLAIMED claim cannot say so either — its predecessor may have filed,
    or answered « incertain » — so it keeps the claim and answers the
    uncertain refusal (:func:`_upload_uncertain`); released, the ticket
    would go back ``en_attente`` and expire past its hour as « rien n'a été
    versé, ouvrez-en un nouveau » (the critic of the « incertain » lot)."""
    ticket = holder.ticket
    params = holder.params
    try:
        if holder.purpose == _PURPOSE_RECEIPT:
            entry = comptabilite_service.lire_ecriture(
                "admin", str(ticket.get("transaction_id") or ""))
            if entry is not None and _receipt_landed(entry, ticket):
                return {"entry": entry}
            return None
        if holder.purpose == "document":
            doc = document_model.get_document_strict(
                str(ticket.get("reserved_document_id") or ""))
            if (doc is not None
                    and doc.get("dossier_id") == ticket.get("dossier_id")
                    and int(doc.get("file_size") or 0)
                    == int(ticket.get("declared_size") or -1)):
                return {"document": doc}
            return None
        if params.get("mode") == "create":
            template = doc_template_model.get_template(
                str(ticket.get("reserved_template_id") or ""), strict=True)
            return {"template": template} if template is not None else None
        digest = str(ticket.get("staged_sha256") or "")
        if not digest:
            return None
        template = doc_template_model.get_template(
            str(params.get("template_id") or ""), strict=True)
    except Exception:
        if holder.reclaimed:
            raise _upload_uncertain(holder)
        _release_upload(holder)
        raise ToolArgumentError(_UPLOAD_RETRY, reason="upload_retry")
    expected = int(params.get("expected_version") or 0)
    if _replacement_landed(template, expected, digest):
        return {"template": template}
    return None


def _residue_part_labels(parts) -> list[str]:
    """Where a residue was found, in the application user's words — each
    label once, in archive order."""
    labels: list[str] = []
    for part in parts:
        label = next((fr for prefix, fr in _PART_LABELS_FR
                      if part.startswith(prefix)), None)
        if label is None:
            label = "liens" if part.endswith(".rels") else "autre partie"
        if label not in labels:
            labels.append(label)
    return labels


def _residue_parts(parts) -> str:
    return ", ".join(_residue_part_labels(parts))


def _residue_listing(scan, *, scrubbed: bool = False) -> tuple[str, str]:
    """``(listing, scrub hint)`` of a scan's residues — identifier, where,
    how often, the first :data:`_RESIDUES_LISTED_MAX` of them. The
    identifiers are the DOSSIER's own data (get_dossier reads them) — and,
    on lot 2B's templatized path, the caller's OWN literals — never content
    of the document; accept_residual must name them exactly. Shared by the
    upload ticket's refusal and the T10 template tools'.

    The hint tells the truth about what scrub_properties can do: it empties
    five properties of ``docProps/core.xml`` and nothing else, so it is
    offered only for a residue there, and only when the scrub has NOT
    already run (*scrubbed*) — after it, or in ``app.xml``/``custom.xml``,
    the property is emptied in Word."""
    listed = []
    for residue in scan.residues[:_RESIDUES_LISTED_MAX]:
        listed.append(
            f"« {residue.identifier} » ({residue.count} fois : "
            f"{_residue_parts(residue.parts)})")
    more = len(scan.residues) - len(listed)
    tail = f" — et {more} autre(s)" if more > 0 else ""
    parts = {p for r in scan.residues for p in r.parts
             if p.startswith("docProps/")}
    if not parts:
        scrub = ""
    elif not scrubbed and "docProps/core.xml" in parts:
        scrub = (
            " Dans les propriétés du document, scrub_properties true efface "
            "le titre, le sujet, l'auteur, le dernier modificateur et la "
            "description ; toute autre propriété s'efface dans Word (Fichier › "
            "Informations › Propriétés).")
    else:
        scrub = (
            " Dans les propriétés du document que l'effacement automatique ne "
            "touche pas (mots-clés, société, propriétés personnalisées…) : "
            "effacez-les dans Word (Fichier › Informations › Propriétés).")
    return f"{'; '.join(listed)}{tail}", scrub


def _residue_refusal(scan, *, scrubbed: bool = False) -> str:
    """The upload ticket's refusal naming each residue (see
    :func:`_residue_listing`)."""
    listing, scrub = _residue_listing(scan, scrubbed=scrubbed)
    return (
        "Le fichier nomme encore le dossier dont il est tiré — un gabarit "
        "vaut pour tout le cabinet, et ceci s'imprimerait dans chaque "
        f"document futur : {listing}. Le fichier a été refusé "
        f"et effacé ; {_NOTHING_FILED} Retirez-les du document (ou remplacez-"
        "les par des champs {{…}}), ou — SEULEMENT si le juriste accepte "
        f"chacun d'eux — {_NEW_TICKET} en les listant, tels qu'écrits ici, "
        f"dans accept_residual.{scrub}"
    )


def _neutral_template_filename(name: str) -> str:
    """The template's OWN name as its file name — never the uploaded
    file's, which may name a client (« Lettre à M. Tremblay.docx »)."""
    cleaned = "".join(
        ch if ch.isprintable() and ch not in "/\\" else "-"
        for ch in (name or "")
    ).strip() or "gabarit"
    return f"{cleaned[:120]}.docx"


def finalize_upload(args: dict) -> dict:
    return run_write("finalize_upload", args,
                     lambda: _finalize_upload_impl(args))


def _finalize_upload_impl(args: dict) -> dict:
    ticket_id = str(args.get("ticket_id") or "").strip()
    if not document_model.is_canonical_uuid4(ticket_id):
        raise ToolArgumentError(
            upload_ticket_model.message_for("introuvable"),
            reason="upload_ticket_closed")
    try:
        claim = upload_ticket_model.claim_ticket(ticket_id)
    except upload_ticket_model.TicketStoreUnavailable as exc:
        raise ToolArgumentError(exc.message, reason="upload_store_unavailable")
    if claim.state == upload_ticket_model.DONE:
        # The first finalizer may have closed the ticket and died before
        # consuming its bytes: consume them now (idempotent).
        upload_ticket_model.discard_staging(claim.ticket)
        return _filed_answer(claim.ticket)
    if not claim.holds:
        if claim.reason == upload_ticket_model.REASON_EXPIRED and claim.ticket:
            # Expired (now, or before): a late upload is never filed.
            upload_ticket_model.discard_staging(claim.ticket)
            _log_upload_finalized("refused", ticket_id=ticket_id,
                                  purpose=claim.ticket.get("purpose"),
                                  reason="expire", settled=True)
        if claim.reason == upload_ticket_model.REASON_BUSY:
            raise ToolArgumentError(claim.message, reason="upload_busy")
        raise ToolArgumentError(claim.message, reason="upload_ticket_closed")

    holder = _UploadHolder(
        claim.ticket, claim.claim_id,
        reclaimed=claim.state == upload_ticket_model.RECLAIMED)
    _held_uid(holder)      # fail closed BEFORE any byte is read
    filed = _already_filed(holder)
    if filed is not None:
        return _complete_filed(holder, filed)
    try:
        blob = upload_ticket_model.staged_blob(holder.ticket)
    except NotFound:
        _release_upload(holder)
        raise ToolArgumentError(_UPLOAD_NOT_RECEIVED,
                                reason="upload_not_received")
    except Exception:
        _release_upload(holder)
        raise ToolArgumentError(_UPLOAD_RETRY, reason="upload_retry")
    if upload_ticket_model.staged_after_window(holder.ticket, blob):
        # A stale claim reclaimed past the hour, over bytes that arrived
        # after it (the first finalizer died holding nothing — its release
        # failed): a late upload is never filed (review of T9).
        _settle_refused(holder, "expire")
        raise ToolArgumentError(
            upload_ticket_model.message_for(upload_ticket_model.REASON_EXPIRED),
            reason="upload_ticket_closed")
    mismatch = upload_ticket_model.staged_mismatch(holder.ticket, blob)
    if mismatch == "taille_differente":
        _settle_refused(holder, mismatch)
        raise ToolArgumentError(_UPLOAD_SIZE_MISMATCH,
                                reason="upload_bytes_mismatch")
    if mismatch:
        _settle_refused(holder, mismatch)
        raise ToolArgumentError(_UPLOAD_MD5_MISMATCH,
                                reason="upload_bytes_mismatch")
    if holder.purpose == "document":
        return _finalize_document_upload(holder, blob)
    if holder.purpose == "gabarit":
        return _finalize_template_upload(holder, blob)
    if holder.purpose == _PURPOSE_RECEIPT:
        return _finalize_receipt_upload(holder, blob)
    # A purpose no branch knows (a record from a future release): never filed
    # through another's branch.
    _release_upload(holder)
    raise ToolArgumentError(upload_ticket_model.message_for(
        upload_ticket_model.REASON_CLOSED), reason="upload_ticket_closed")


def _complete_filed(holder: _UploadHolder, filed: dict) -> dict:
    """Close a ticket whose destination was ALREADY filed (an interrupted
    finalization) and answer with it."""
    warnings: list[str] = []
    ticket = holder.ticket
    if "entry" in filed:
        entry = filed["entry"]
        tx_id = str(ticket.get("transaction_id") or "")
        _complete_upload(holder, {"transaction_id": tx_id}, warnings)
        copy = _receipt_dossier_copy(entry, holder, warnings)
        _log_upload_finalized("success", ticket_id=holder.ticket_id,
                              purpose=_PURPOSE_RECEIPT, transaction_id=tx_id,
                              already_finalized=True,
                              dossier_copy=(copy or {}).get("status"))
        return _uploaded_receipt_payload(ticket, entry, already=True,
                                         copy=copy, warnings=warnings)
    if "document" in filed:
        doc = filed["document"]
        _complete_upload(holder, {"document_id": doc["id"]}, warnings)
        _log_upload_finalized("success", ticket_id=holder.ticket_id,
                              purpose="document", document_id=doc.get("id"),
                              already_finalized=True)
        return _uploaded_document_payload(ticket, doc, already=True,
                                          warnings=warnings)
    template = filed["template"]
    _complete_upload(holder, {"template_id": template["id"],
                              "version": int(template.get("version") or 1)},
                     warnings)
    _log_upload_finalized("success", ticket_id=holder.ticket_id,
                          purpose="gabarit", template_id=template.get("id"),
                          already_finalized=True)
    return _uploaded_template_payload(
        ticket, template, already=True, leak_scan=None, scrubbed=None,
        replaced_version=_replaced_version(
            ticket, int(template.get("version") or 1)),
        warnings=warnings)


def _content_refused(holder: _UploadHolder, errors: list[str]) -> ToolArgumentError:
    """Settle a ticket whose FILE the model refused, and word the refusal."""
    _settle_refused(holder, "contenu_refuse")
    return ToolArgumentError(
        f"{' '.join(errors)} Le fichier téléversé a été refusé et effacé ; "
        f"{_NOTHING_FILED} Corrigez-le, puis {_NEW_TICKET}.",
        reason="upload_content_refused",
    )


def _held_uid(holder: _UploadHolder) -> str:
    """The owner uid for a claimed ticket — its claim released when the
    identity cannot be established (nothing filed; the bytes wait). Not on
    a RECLAIMED claim: it runs before the destination is read, and the
    predecessor may have filed — that claim is kept and the outcome is
    uncertain (:func:`_upload_uncertain`), never « rien n'a été versé »."""
    try:
        return _upload_uid()
    except ToolArgumentError:
        if holder.reclaimed:
            raise _upload_uncertain(holder)
        _release_upload(holder)
        raise


def _finalize_document_upload(holder: _UploadHolder, blob) -> dict:
    ticket = holder.ticket
    try:
        uid = _upload_uid()
    except ToolArgumentError:
        _release_upload(holder)
        raise
    dossier_id = str(ticket.get("dossier_id") or "")
    dossier = dossier_model.get_dossier(dossier_id)
    if dossier is None:
        _release_upload(holder)
        raise ToolArgumentError(_UPLOAD_DOSSIER_UNREADABLE,
                                reason="upload_retry")
    metadata = dict(ticket.get("bound_metadata") or {})
    presumed = bool(metadata.get("category"))
    folder_id = str(metadata.get("folder_id") or "")
    if folder_id:
        # Re-read STRICTLY: the ingestion's own folder check fails open to
        # « introuvable », and on that word the ticket would be settled —
        # its bytes (up to 200 MB) consumed — for a read that merely blipped.
        try:
            folders = folder_model.list_dossier_folders(dossier_id)
        except Exception:
            _release_upload(holder)
            raise ToolArgumentError(_UPLOAD_RETRY, reason="upload_retry")
        if not any(f.get("id") == folder_id for f in folders):
            raise _content_refused(holder, [
                "Le dossier de classement nommé à l'ouverture du ticket a été "
                "supprimé depuis."])
    doc, errors = document_model.ingest_blob_as_document(
        blob, dossier_id, dossier.get("file_number", "") or "",
        str(ticket.get("original_filename") or ""), metadata, uid,
        document_id=str(ticket.get("reserved_document_id") or ""),
        # D15: a category Claude chose is PRESUMED; without one, the
        # record's default reads as the application's, like the portal's.
        category_source="mcp" if presumed else "juriste",
    )
    if doc is None:
        if concurrency.is_outcome_uncertain(errors):
            # FIRST, before the retryable check and before the content
            # refusal — which would settle the ticket refusé and DISCARD the
            # bytes of a document that may be filed. Neither claim is
            # released (_upload_uncertain).
            raise _upload_uncertain(holder)
        if set(errors) & set(document_model.RETRYABLE_INGEST_ERRORS):
            _release_upload(holder)
            raise ToolArgumentError(_UPLOAD_RETRY, reason="upload_retry")
        raise _content_refused(holder, errors)

    # ── Committed: nothing below may refuse. ───────────────────────────
    warnings: list[str] = []
    _complete_upload(holder, {"document_id": doc["id"]}, warnings)
    if presumed:
        warnings.append(
            "La catégorie reste PRÉSUMÉE jusqu'à ce que le juriste la confirme "
            "dans l'application."
        )
    _log_upload_finalized("success", ticket_id=holder.ticket_id,
                          purpose="document", document_id=doc.get("id"),
                          dossier_id=dossier_id, already_finalized=False)
    return _uploaded_document_payload(ticket, doc, already=False,
                                      warnings=warnings)


def _template_write_failed(holder: _UploadHolder,
                           errors: list[str]) -> ToolArgumentError:
    """A template model refusal: a store blip keeps the bytes for a retry;
    a refusal of the file itself settles the ticket."""
    if set(errors) & _TEMPLATE_RETRYABLE_ERRORS:
        _release_upload(holder)
        return ToolArgumentError(_UPLOAD_RETRY, reason="upload_retry")
    return _content_refused(holder, errors)


def _scan_source_dossier(holder: _UploadHolder, data: bytes,
                         warnings: list[str]) -> dict:
    """The leak scan against the bound source dossier — FAIL CLOSED: a
    scan that could not read every party releases the claim (nothing is
    filed, the bytes wait), and a residue not accepted at begin_upload
    settles the ticket, naming each one."""
    params = holder.params
    dossier = dossier_model.get_dossier(str(holder.ticket.get("dossier_id")))
    if dossier is None:
        _release_upload(holder)
        raise ToolArgumentError(_UPLOAD_DOSSIER_UNREADABLE,
                                reason="upload_retry")
    try:
        identifiers = identifiers_service.dossier_identifiers(dossier)
    except identifiers_service.IdentifiersUnavailable:
        _release_upload(holder)
        raise ToolArgumentError(
            "Le contrôle des identifiants n'a pas pu lire toutes les parties "
            f"du dossier source : {_NOTHING_FILED} Le fichier reçu est "
            "conservé et le ticket reste ouvert — rappelez finalize_upload "
            "dans un instant.", reason="upload_retry")
    try:
        scan = scan_identifiers(
            data, identifiers, accept=list(params.get("accept_residual") or []))
    except LeakScanError as exc:
        raise _content_refused(holder, [str(exc)])
    if scan.residues:
        _settle_refused(holder, "identifiants_residuels")
        raise ToolArgumentError(
            _residue_refusal(scan, scrubbed=bool(params.get("scrub_properties"))),
            reason="upload_residue")
    if scan.accepted:
        warnings.append(
            f"{len(scan.accepted)} identifiant(s) du dossier source restent "
            "dans le gabarit, acceptés : ils s'imprimeront dans chaque "
            "document tiré de ce gabarit."
        )
    if scan.unused_accept:
        # A clean file with a stale acceptance is harmless — any residue
        # present would have refused above — but the caller believes
        # something is accepted that is not there.
        warnings.append(
            f"{len(scan.unused_accept)} entrée(s) d'accept_residual ne "
            "correspondent à aucun identifiant trouvé dans le fichier."
        )
    return {"performed": True, "accepted": len(scan.accepted),
            "unused_accept": len(scan.unused_accept),
            "skipped": len(scan.skipped),
            "parts_scanned": len(scan.parts_scanned)}


def _receipt_dossier_copy(entry: dict, holder: _UploadHolder,
                          warnings: list[str]) -> Optional[dict]:
    """The follow-on of a receipt attach: a COPY in the entry's dossier
    « Mandat › Déboursés », filed as the web's finalizer files one
    (services/pieces_justificatives), under the ticket's reserved document
    id — so a reclaimed finalization files ONE copy. Never raises: the
    receipt IS attached, and a copy that could not be filed is a warning
    (the entry page offers « Verser une copie au dossier »). ``None`` when
    the entry is no standing dépense of a dossier."""
    if not pieces_service.admissible(entry):
        return None
    dossier_id = str(entry.get("dossier_id") or "")
    try:
        uid = _upload_uid()
        versement = pieces_service.verser_recu_au_dossier(
            str(entry.get("id") or holder.ticket.get("transaction_id") or ""),
            uid, document_id=str(holder.ticket.get("reserved_document_id") or ""))
    except Exception:
        log_unexpected("mcp upload: receipt copy to dossier failed",
                       exc_info=False, ticket_id=holder.ticket_id)
        warnings.append(
            "La pièce est jointe, mais sa copie au dossier n'a pas pu être "
            "versée : elle se verse depuis la fiche de l'écriture.")
        return {"status": pieces_service.REFUSEE, "document_id": None,
                "dossier_id": dossier_id}
    if versement.code == pieces_service.INCERTAINE:
        warnings.append(
            "La copie au dossier a PEUT-ÊTRE été versée : vérifiez « Mandat › "
            "Déboursés » avant de la verser de nouveau depuis la fiche.")
    elif versement.document is None:
        warnings.append(
            "La pièce est jointe, mais sa copie au dossier n'a pas pu être "
            "versée : elle se verse depuis la fiche de l'écriture.")
    return {"status": versement.code,
            "document_id": (versement.document or {}).get("id"),
            "dossier_id": dossier_id}


def _finalize_receipt_upload(holder: _UploadHolder, blob) -> dict:
    """File the checked bytes as the pièce justificative of the ticket's
    entry — through the accounting service to the model's door
    (models/admin_ledger.attach_uploaded_receipt), which re-checks the bound
    precondition in its transaction and never deletes. Its codes map onto
    the upload's own answers: uncertain keeps the claim; a store failure
    releases it (the bytes wait); a receipt changed since begin settles the
    ticket and says stale; a gone entry or refused bytes settle it
    refused."""
    ticket = holder.ticket
    try:
        uid = _upload_uid()
    except ToolArgumentError:
        _release_upload(holder)
        raise
    tx_id = str(ticket.get("transaction_id") or "")
    params = ticket.get("receipt_params") or {}
    outcome = comptabilite_service.joindre_piece_televersee(
        tx_id, blob, object_id=holder.ticket_id,
        filename=str(ticket.get("original_filename") or ""), uid=uid,
        expected_path=str(params.get("expected_path") or ""),
        expected_md5=str(params.get("expected_md5") or ""),
    )
    code = outcome.code
    if code == comptabilite_service.RECEIPT_UNCERTAIN:
        raise _upload_uncertain(holder)
    if code == comptabilite_service.RECEIPT_UNAVAILABLE:
        _release_upload(holder)
        raise ToolArgumentError(_UPLOAD_RETRY, reason="upload_retry")
    if code == comptabilite_service.RECEIPT_CHANGED:
        _settle_refused(holder, "piece_modifiee")
        raise ToolArgumentError(
            f"{' '.join(outcome.errors)} Le fichier téléversé a été effacé ; "
            "relisez get_admin_ledger, puis — s'il faut toujours la joindre ou "
            f"la remplacer — {_NEW_TICKET}.", reason="stale_etag")
    if code not in (comptabilite_service.RECEIPT_ATTACHED,
                    comptabilite_service.RECEIPT_ALREADY):
        raise _content_refused(holder, outcome.errors)

    # ── Committed: nothing below may refuse. ───────────────────────────
    entry = outcome.entry or {}
    already = code == comptabilite_service.RECEIPT_ALREADY
    warnings: list[str] = []
    _complete_upload(holder, {"transaction_id": tx_id}, warnings)
    if outcome.replaced:
        warnings.append(
            "La pièce justificative précédente est remplacée ; son fichier "
            "reste conservé.")
    copy = _receipt_dossier_copy(entry, holder, warnings)
    _log_upload_finalized("success", ticket_id=holder.ticket_id,
                          purpose=_PURPOSE_RECEIPT, transaction_id=tx_id,
                          replaced=outcome.replaced, already_finalized=already,
                          dossier_copy=(copy or {}).get("status"))
    return _uploaded_receipt_payload(
        ticket, entry, already=already, copy=copy, warnings=warnings)


def _finalize_template_upload(holder: _UploadHolder, blob) -> dict:
    ticket = holder.ticket
    params = holder.params
    warnings: list[str] = []
    try:
        data = upload_ticket_model.read_staged_bytes(ticket, blob)
    except upload_ticket_model.StagedBytesChanged:
        _settle_refused(holder, "empreinte_differente")
        raise ToolArgumentError(_UPLOAD_MD5_MISMATCH,
                                reason="upload_bytes_mismatch")
    except Exception:
        _release_upload(holder)
        raise ToolArgumentError(_UPLOAD_RETRY, reason="upload_retry")

    scrubbed: Optional[list[str]] = None
    if params.get("scrub_properties"):
        try:
            result = scrub_core_properties(data)
        except LeakScanError as exc:
            raise _content_refused(holder, [str(exc)])
        data, scrubbed = result.data, list(result.emptied)

    if ticket.get("dossier_id"):
        leak = _scan_source_dossier(holder, data, warnings)
    elif params.get("aucun_dossier_source") is True:
        leak = {"performed": False, "accepted": 0, "unused_accept": 0,
                "skipped": 0, "parts_scanned": 0}
        warnings.append(_NO_SOURCE_WARNING)
    else:
        # A ticket that neither names a source dossier nor declares none —
        # the ticket model refuses to open one since the fixups of lot 2A;
        # one stored before is never filed unchecked (fail CLOSED).
        _settle_refused(holder, "sans_dossier_source")
        raise ToolArgumentError(
            "Ce ticket ne nomme pas le dossier dont le gabarit est tiré et "
            "ne déclare pas qu'il n'en vient d'aucun : il n'est pas versé "
            f"sans ce contrôle, et le fichier a été effacé. {_NOTHING_FILED} "
            f"{_NEW_TICKET[0].upper()}{_NEW_TICKET[1:]} en nommant "
            "dossier_id, ou avec aucun_dossier_source: true.",
            reason="upload_residue",
        )
    if params.get("mode") == "create":
        return _create_uploaded_template(holder, data, leak, scrubbed,
                                         warnings)
    return _replace_uploaded_template(holder, data, leak, scrubbed, warnings)


# Bibliothèque (2026-11-11): a contract model is never filled — neither
# « tel quel » printing nor fragmented or dropped fields concern it; only
# the fields it may still hold, which never fill, are worth saying.
_MODELE_NEVER_FILLED = (
    "Ce modèle ne se remplit jamais : l'avocat le télécharge et l'adapte "
    "dans Word — fill_gabarit le refuse."
)
_MODELE_FIELDS_NEVER_FILLED = (
    "Ce modèle contient des champs {{…}} qui ne seront jamais remplis : "
    "pour les remplir, il lui faut le type « gabarit »."
)


def _kept_version_warning(template: dict, version: int) -> str:
    where = ("Bibliothèque › Modèles" if doc_template_model.is_modele(template)
             else "Gabarits")
    return (f"La version {version} est conservée : le juriste peut la "
            f"rétablir dans l'application ({where}).")


def _template_file_warnings(template: dict) -> list[str]:
    warnings: list[str] = []
    if doc_template_model.is_modele(template):
        if template.get("placeholders"):
            warnings.append(_MODELE_FIELDS_NEVER_FILLED)
        return warnings
    fragmented = template.get("validation_warnings") or []
    if fragmented:
        warnings.append(
            f"Word a fragmenté {len(fragmented)} champ(s) de ce gabarit : ils "
            "ne se rempliront pas tant qu'ils n'auront pas été retapés d'un "
            "seul trait dans Word (voir validation_warnings)."
        )
    if not template.get("placeholders"):
        warnings.append(
            "Ce gabarit ne contient aucun champ {{…}} : il s'imprimera tel "
            "quel."
        )
    return warnings


def _create_uploaded_template(holder: _UploadHolder, data: bytes,
                              leak: dict, scrubbed: Optional[list[str]],
                              warnings: list[str]) -> dict:
    params = holder.params
    kind = params.get("kind") or "gabarit"
    try:
        uid = _upload_uid()
    except ToolArgumentError:
        _release_upload(holder)
        raise
    template, errors = doc_template_model.create_template(
        io.BytesIO(data), _neutral_template_filename(params.get("name", "")),
        len(data),
        {"name": params.get("name", ""),
         "description": params.get("description", ""),
         "category": params.get("category") or "autre", "kind": kind},
        uid, template_id=str(holder.ticket.get("reserved_template_id") or ""),
        source_dossier_id=str(holder.ticket.get("dossier_id") or ""),
    )
    if template is None:
        raise _template_write_failed(holder, errors)

    # ── Committed: nothing below may refuse. ───────────────────────────
    _complete_upload(holder, {"template_id": template["id"], "version": 1},
                     warnings)
    if kind in doc_template_model.SPECIAL_KINDS:
        warnings.append(
            "Ce gabarit de type « "
            f"{doc_template_model.KIND_LABELS.get(kind, kind)} » n'est PAS le "
            "gabarit actif : seul le juriste le désigne, dans l'application "
            "(Gabarits)."
        )
    warnings.extend(_template_file_warnings(template))
    _log_upload_finalized("success", ticket_id=holder.ticket_id,
                          purpose="gabarit", template_id=template.get("id"),
                          template_mode="create", already_finalized=False)
    return _uploaded_template_payload(
        holder.ticket, template, already=False, leak_scan=leak,
        scrubbed=scrubbed, replaced_version=None, warnings=warnings)


def _install_replacement(holder: _UploadHolder, data: bytes, current: dict,
                         digest: str) -> tuple[dict, bool]:
    """Write the new version of *current* — the digest recorded FIRST, so
    a reclaim can recognise this replacement if it lands and this call
    dies before closing the ticket. ``(template, changed)``."""
    params = holder.params
    template_id = str(params.get("template_id") or "")
    expected = int(params.get("expected_version") or 0)
    try:
        recorded = upload_ticket_model.record_staged_digest(
            holder.ticket_id, claim_id=holder.claim_id, sha256=digest)
    except upload_ticket_model.TicketStoreUnavailable:
        _release_upload(holder)
        raise ToolArgumentError(_UPLOAD_RETRY, reason="upload_retry")
    if not recorded:
        # Reclaimed by another finalizer meanwhile: it holds the ticket.
        raise ToolArgumentError(upload_ticket_model.message_for("en_cours"),
                                reason="upload_busy")
    template, errors, changed = doc_template_model.update_template(
        template_id, {}, io.BytesIO(data),
        _neutral_template_filename(current.get("name", "")), len(data),
        expected_version=expected,
        source_dossier_id=str(holder.ticket.get("dossier_id") or ""),
    )
    if template is not None:
        return template, changed
    if concurrency.STALE_ETAG_ERROR not in errors:
        raise _template_write_failed(holder, errors)
    try:
        again = doc_template_model.get_template(template_id, strict=True)
    except doc_template_model.TemplateReadError:
        _release_upload(holder)
        raise ToolArgumentError(_UPLOAD_RETRY, reason="upload_retry")
    if _replacement_landed(again, expected, digest):
        return again, True
    _settle_refused(holder, "contenu_refuse")
    raise ToolArgumentError(
        "Une autre version du gabarit a été installée pendant le versement : "
        f"le fichier téléversé a été effacé ; {_NOTHING_FILED} Relisez le "
        f"gabarit (list_templates), puis {_NEW_TICKET}.", reason="stale_etag")


def _replace_uploaded_template(holder: _UploadHolder, data: bytes,
                               leak: dict, scrubbed: Optional[list[str]],
                               warnings: list[str]) -> dict:
    params = holder.params
    template_id = str(params.get("template_id") or "")
    expected = int(params.get("expected_version") or 0)
    digest = hashlib.sha256(data).hexdigest()
    try:
        current = doc_template_model.get_template(template_id, strict=True)
    except doc_template_model.TemplateReadError:
        _release_upload(holder)
        raise ToolArgumentError(_UPLOAD_RETRY, reason="upload_retry")
    if current is None:
        raise _content_refused(holder, [
            "Le gabarit à remplacer n'existe plus."])
    landed = _replacement_landed(current, expected, digest)
    if landed:
        template, changed = current, True
    elif int(current.get("version") or 1) != expected:
        stored = int(current.get("version") or 1)
        _settle_refused(holder, "contenu_refuse")
        raise ToolArgumentError(
            f"Le gabarit est passé à la version {stored} depuis l'ouverture "
            f"du ticket (version attendue : {expected}) : ce fichier aurait "
            "remplacé une version que personne n'a relue. Le fichier "
            f"téléversé a été effacé ; {_NOTHING_FILED} Relisez le gabarit "
            f"(list_templates), puis {_NEW_TICKET} avec la bonne "
            "expected_version.", reason="stale_etag")
    else:
        template, changed = _install_replacement(holder, data, current, digest)

    # ── Committed (or identical): nothing below may refuse. ────────────
    version = int(template.get("version") or 1)
    _complete_upload(holder, {"template_id": template_id, "version": version},
                     warnings)
    replaced = expected if changed and version == expected + 1 else None
    if replaced is None:
        warnings.append(
            "Le fichier téléversé est identique à la version en vigueur "
            f"(v{version}) : aucune nouvelle version n'a été créée."
        )
    else:
        warnings.append(_kept_version_warning(template, replaced))
        # The same NEW-FILE warnings update_template gives (completeness
        # critic of lot 2A — the T10 review's parity finding): a new file
        # for the ACTIVE template prints at once on every document of its
        # kind, a field the previous version printed may be gone, and an
        # active note-print template without {{note.contenu}} prints notes
        # WITHOUT their text from this moment. Pure over the records read.
        active = doc_template_model.is_active(template)
        if active:
            kind = template.get("kind") or ""
            warnings.append(
                "Ce gabarit est le gabarit ACTIF des « "
                f"{doc_template_model.ACTIVE_KIND_NAMES.get(kind, kind)} » : "
                f"la version {version} s'imprime dès maintenant sur chaque "
                "document de ce type. Sa désignation n'a pas changé."
            )
        if not landed:
            # The version BEFORE this upload is known only when this call
            # installed it (a landed replay holds the new version alone).
            warnings += _dropped_fields_warning(current, template)
        warnings += _special_kind_file_warnings(
            template.get("kind") or "gabarit", _template_placeholders(template),
            active_kept_version=replaced if active else None)
    warnings.extend(_template_file_warnings(template))
    _log_upload_finalized("success", ticket_id=holder.ticket_id,
                          purpose="gabarit", template_id=template_id,
                          template_mode="replace", version=version,
                          already_finalized=False)
    return _uploaded_template_payload(
        holder.ticket, template, already=False, leak_scan=leak,
        scrubbed=scrubbed, replaced_version=replaced, warnings=warnings)


# A template write that failed on the STORE, not on the file: the bytes are
# kept for a retry (the claim is released). Everything else the template
# model refuses is about the file itself, and settles the ticket.
_TEMPLATE_RETRYABLE_ERRORS = frozenset({
    doc_template_model.UPLOAD_ERROR,
    doc_template_model.SAVE_ERROR,
    doc_template_model.READ_ERROR,
    doc_template_model.VERSION_IN_PROGRESS_ERROR,
})


# ── create_template / update_template (WRITE) — templates from a stored .docx
#
# Plan D5 (interpretation A) and D11, lot 2A T10. A Word document ALREADY in
# a dossier becomes a firm-wide gabarit — a new one, or a new VERSION of an
# existing one — its bytes UNCHANGED, bar the opt-in scrub of its core
# document properties. Turning its literals into {{…}} fields is lot 2B:
# create_template's `substitutions` and preview_templatize (further down).
#
# The leak scan is NOT optional here, as it is for an upload ticket that
# names no dossier: a stored document names its own dossier, and its file is
# always checked against it, fail CLOSED — an unreadable dossier, party or
# package refuses, never « nothing found ». Everything is judged BEFORE the
# template model is reached, so a refusal writes nothing at all.
#
# The template model owns the rest: the metadata whitelist (it has no
# designation key — the « actif » designation is never touched, D11), the
# create-only v{N} object, the write-once version entry that KEEPS the
# previous file, the kind guard on the designated template, the commit note.
# The source document is only READ (NEVER « document »). Templates and
# documents are not DAV-exposed: no CTag anywhere here.

_TEMPLATE_SUBJECT = "Ce gabarit a été modifié"
_NOTHING_MODIFIED = "Rien n'a été modifié."
_TEMPLATE_METADATA_KEYS = ("name", "description", "category", "kind")
# The arguments of a FILE replacement. Refused beside metadata — two
# gestures, two calls: a version event is not a record edit (the upload
# ticket's replace mode draws the same line) — and without a source, where
# they would be silently ignored. `accept_residual` belongs to both modes
# since the fixups of lot 2A: residues of a new FILE, or of a new NAME.
_TEMPLATE_FILE_KEYS = ("source_document_id", "expected_version",
                       "scrub_properties")
_TEMPLATE_UNKNOWN = (
    "`template_id` : aucun gabarit ne porte cet identifiant — prenez-le dans "
    f"list_templates. {_NOTHING_MODIFIED}"
)
_TEMPLATE_CATEGORY_REFUSED = (
    "`category` : un gabarit est « procédure », « correspondance » ou "
    "« autre » — sa propre taxonomie, jamais celle des documents."
)
_DROPPED_FIELDS_LISTED_MAX = 20


def _log_template_write(event: str, **fields: Any) -> None:
    """``template_uploaded`` / ``template_updated`` with ``source="mcp"`` —
    ids only when id-shaped, counts and names of FIELDS; never a template
    name, a file name or an identifier. Never raises: it follows the
    commit, where a raise would report a written template as a failure."""
    try:
        from utils.logging_setup import log_template_event

        clean = {k: v for k, v in fields.items() if v is not None}
        for key in ("template_id", "dossier_id", "source_document_id"):
            if key in clean:
                clean[key] = loggable_id(clean[key])
                if clean[key] is None:
                    del clean[key]
        log_template_event(event, source="mcp", **clean)
    except Exception:
        from utils.logging_setup import log_unexpected

        log_unexpected("mcp template logging failed", exc_info=False)


def _template_source_too_large(nothing: str, arg: str = "source_document_id"
                               ) -> ToolArgumentError:
    return ToolArgumentError(
        f"`{arg}` : ce document dépasse 10 Mo, la taille maximale "
        f"d'un gabarit. {nothing}"
    )


def _template_source(document_id: str, nothing: str, *,
                     arg: str = "source_document_id") -> tuple[dict, str, list]:
    """The stored .docx a template is taken from, its dossier id and that
    dossier's identifiers — each read fail CLOSED, and all of it BEFORE a
    byte is downloaded (the size gate runs on the stored metadata).

    The identifiers are those of the document's OWN dossier, never one the
    caller names: a file's residue is the matter it was written for. *arg*
    names the argument in the refusals (``document_id`` for lot 2B's
    ``preview_templatize``)."""
    unknown = (
        f"`{arg}` : document introuvable. Prenez son identifiant "
        f"dans list_documents. {nothing}"
    )
    if not document_model.is_addressable_id(document_id):
        raise ToolArgumentError(unknown)
    try:
        src = document_model.get_document_strict(document_id)
    except Exception:
        raise ToolArgumentError(
            f"Lecture du document source impossible — réessayez. {nothing}")
    if src is None:
        raise ToolArgumentError(unknown)
    filename = str(src.get("filename") or "")
    if src.get("file_type") != _DOCX_MIME or not filename.lower().endswith(".docx"):
        raise ToolArgumentError(
            f"`{arg}` : un gabarit est un document Word (.docx) — "
            f"celui-ci est d'un autre format. {nothing}"
        )
    try:
        declared = int(src.get("file_size") or 0)
    except (TypeError, ValueError):
        declared = 0
    if declared > doc_template_model.MAX_TEMPLATE_SIZE:
        raise _template_source_too_large(nothing, arg)
    dossier_id = str(src.get("dossier_id") or "")
    if not dossier_id:
        raise ToolArgumentError(
            "Le document source n'est rattaché à aucun dossier : ses "
            "identifiants ne peuvent pas être contrôlés, et un gabarit n'est "
            f"jamais enregistré sans ce contrôle. {nothing}"
        )
    dossier = dossier_model.get_dossier(dossier_id)
    if dossier is None:
        raise ToolArgumentError(
            "Le dossier du document source est introuvable ou illisible pour "
            "le moment : ses identifiants ne peuvent pas être contrôlés. "
            f"{nothing} Réessayez dans un instant."
        )
    try:
        identifiers = identifiers_service.dossier_identifiers(dossier)
    except identifiers_service.IdentifiersUnavailable:
        raise ToolArgumentError(
            "Le contrôle des identifiants n'a pas pu lire toutes les parties "
            f"du dossier du document source. {nothing} Réessayez dans un "
            "instant."
        )
    return src, dossier_id, identifiers


def _template_source_bytes(document_id: str, nothing: str, *,
                           arg: str = "source_document_id") -> bytes:
    """The source document's bytes, bounded at a template's 10 MB (re-checked
    on the byte count: stale metadata must not smuggle a larger file in)."""
    data, why = document_model.get_document_bytes(
        document_id, max_bytes=doc_template_model.MAX_TEMPLATE_SIZE)
    if data is not None:
        return data
    if why == "too_large":
        raise _template_source_too_large(nothing, arg)
    if why == "no_storage_path":
        raise ToolArgumentError(
            "Ce document n'a pas de fichier enregistré : rien à reprendre "
            f"comme gabarit. {nothing}"
        )
    raise ToolArgumentError(
        "Le fichier du document source est introuvable ou illisible pour le "
        f"moment — réessayez. {nothing}"
    )


def _template_name_accepted(name: str, identifiers: list, accept: list[str],
                            nothing: str) -> tuple[str, ...]:
    """A NEW template's name, against the source dossier's identifiers —
    the review of T9's rule: the name is not in the package the scan reads,
    yet it prints into the name of every document generated from it, for
    every future client, and it is the template's file name too. Returns
    the identifiers accepted there; refuses the others, naming them — the
    dossier's own data — never quoting the name the caller sent."""
    try:
        found = text_residues(name, identifiers, accept=accept)
    except LeakScanError as exc:
        raise ToolArgumentError(f"{exc.message} {nothing}")
    if found.residues:
        listed = "; ".join(
            f"« {r} »" for r in found.residues[:_RESIDUES_LISTED_MAX])
        more = len(found.residues) - _RESIDUES_LISTED_MAX
        tail = f" — et {more} autre(s)" if more > 0 else ""
        raise ToolArgumentError(
            "Le nom du gabarit (`name`) nomme encore le dossier du document "
            f"source : {listed}{tail}. Ce nom s'imprimerait dans le nom de "
            "chaque document tiré de ce gabarit, pour tout le cabinet. "
            "Donnez-lui un nom neutre — ou, SEULEMENT si le juriste accepte "
            "chacun d'eux, listez-les, tels qu'écrits ici, dans "
            f"accept_residual. {nothing}",
            reason="template_residue",
        )
    return tuple(found.accepted)


def _template_file_checked(
    data: bytes, identifiers: list, accept: list[str], *, scrub: bool,
    dossier_id: str, name_accepted: tuple[str, ...], nothing: str,
    templatized: bool = False, already_scrubbed: bool = False,
) -> tuple[bytes, Optional[list[str]], dict, list[str]]:
    """The file as it will be stored: validated as a template, scrubbed when
    asked, then scanned against the source dossier — fail CLOSED. Returns
    ``(data, scrubbed, report, warnings)``; every accepted residue is
    echoed, by name, in the warnings (plan: the acceptance is visible where
    it lands).

    *templatized* (lot 2B): *data* is the RESULT of the substitutions and
    *identifiers* carries their literals too — the refusal then says what
    stays behind after them and how to reach it. *already_scrubbed*: the
    caller emptied the core properties before (the templatized path always
    does), so the refusal never offers scrub_properties as the remedy."""
    validation = validate_template(data)
    if validation.errors:
        raise ToolArgumentError(f"{' '.join(validation.errors)} {nothing}")
    scrubbed: Optional[list[str]] = None
    if scrub:
        try:
            result = scrub_core_properties(data)
        except LeakScanError as exc:
            raise ToolArgumentError(f"{exc.message} {nothing}")
        data, scrubbed = result.data, list(result.emptied)
    try:
        scan = scan_identifiers(data, identifiers, accept=accept)
    except LeakScanError as exc:
        raise ToolArgumentError(f"{exc.message} {nothing}")
    if scan.residues:
        listing, scrub_hint = _residue_listing(
            scan, scrubbed=scrub or already_scrubbed)
        if templatized:
            raise ToolArgumentError(
                _templatized_residue_refusal(listing, scrub_hint, nothing),
                reason="template_residue",
            )
        raise ToolArgumentError(
            "Le fichier nomme encore le dossier du document dont il est tiré "
            "— un gabarit vaut pour tout le cabinet, et ceci s'imprimerait "
            f"dans chaque document futur : {listing}. {nothing} Retirez-les "
            "du fichier dans Word (ou remplacez-les par des champs "
            "{{…}}), versez-le de nouveau au dossier et reprenez-le — ou, "
            "SEULEMENT si le juriste accepte chacun d'eux, rappelez en les "
            f"listant, tels qu'écrits ici, dans accept_residual.{scrub_hint}",
            reason="template_residue",
        )
    name_keys = {fold_key(s) for s in name_accepted}
    unused = [a for a in scan.unused_accept if fold_key(a) not in name_keys]
    report = {
        "performed": True,
        "dossier_id": dossier_id,
        "accepted": len(scan.accepted),
        "accepted_residues": [
            {"identifier": r.identifier, "count": r.count,
             "where": _residue_part_labels(r.parts)}
            for r in scan.accepted
        ],
        "accepted_in_name": list(name_accepted),
        "unused_accept": len(unused),
        "skipped": len(scan.skipped),
        "parts_scanned": len(scan.parts_scanned),
    }
    warnings = [
        f"« {r.identifier} » reste dans le gabarit ({r.count} fois : "
        f"{_residue_parts(r.parts)}), accepté : il s'imprimera dans chaque "
        "document tiré de ce gabarit, pour tout client."
        for r in scan.accepted
    ]
    warnings += [
        f"« {s} » reste dans le NOM du gabarit, accepté : il s'imprimera dans "
        "le nom de chaque document tiré de ce gabarit."
        for s in name_accepted
    ]
    if unused:
        # A stale acceptance is harmless — any residue present would have
        # refused above — but the caller believes something is accepted
        # that is not there.
        warnings.append(
            f"{len(unused)} entrée(s) d'accept_residual ne correspondent à "
            "aucun identifiant trouvé."
        )
    return data, scrubbed, report, warnings


def _source_protection_warning(src: dict) -> list[str]:
    """A qualified-privileged source — the scan read names and numbers,
    never the TEXT, which now serves every client.

    Computed BEFORE the template write by its callers (review of T10):
    after the commit nothing may raise, and this reads a stored shape — a
    cache that is not a mapping yields no warning, never an exception that
    would report a written template as a failure."""
    analyse = src.get("analyse")
    level = analyse.get("niveau_protection") if isinstance(analyse, dict) else None
    if not isinstance(level, int) or isinstance(level, bool) or level < 1:
        return []
    return [
        f"Le document source est qualifié « {_NIVEAU_LABELS_FR.get(level, '')} » "
        f"(niveau {level}) : le contrôle n'a porté que sur les noms, numéros "
        "et adresses de son dossier, jamais sur le texte — qui vaudra "
        "désormais pour tout le cabinet. Relisez-le."
    ]


def _special_kind_file_warnings(
    kind: str, placeholders: list[str], *,
    active_kept_version: Optional[int] = None,
) -> list[str]:
    """A note-print template with nowhere to print a note.

    Not designated (a creation, a kind change, a new file for a template
    that is not the active one): the consequence is conditional — once
    designated, create_document would refuse it, and « Imprimer (Word) »
    would print a note WITHOUT its text (``utils.note_docx`` skips the
    field; it refuses nothing). The ACTIVE template's new file
    (*active_kept_version* = the version kept): the consequence is NOW, and
    the way back is named — review of T10: a conditional « désigné actif »
    about a template that already is misstates what just happened."""
    if kind != "note" or RICH_FIELD in placeholders:
        return []
    field = f"« {{{{{RICH_FIELD}}}}} » (écrit exactement ainsi)"
    if active_kept_version is not None:
        return [
            "Ce gabarit est le gabarit « Note (impression) » ACTIF et sa "
            f"nouvelle version ne porte pas {field} : dès maintenant, "
            "« Imprimer (Word) » produit une note SANS son texte, et "
            "create_document refuse. Le juriste peut rétablir la version "
            f"{active_kept_version} dans l'application (Gabarits), ou une "
            "version qui porte ce champ peut être installée."
        ]
    return [
        f"Ce gabarit « Note (impression) » ne porte pas {field} : désigné "
        "actif, il n'aurait nulle part où imprimer le texte d'une note."
    ]


def _model_refusal(errors: list[str], nothing: str) -> ToolArgumentError:
    """The template model's own French errors, closed by *nothing* — unless
    they already say what was not written (READ_ERROR,
    VERSION_IN_PROGRESS_ERROR… end on « Rien n'a été modifié : réessayez »),
    where a second « Rien n'a été modifié. » would only repeat it."""
    text = " ".join(errors)
    if "Rien n'a été" in text or "rien n'a été" in text:
        return ToolArgumentError(text)
    return ToolArgumentError(f"{text} {nothing}")


def _never_active_warning(kind: str) -> list[str]:
    if kind not in doc_template_model.SPECIAL_KINDS:
        return []
    return [
        "Ce gabarit de type « "
        f"{doc_template_model.KIND_LABELS.get(kind, kind)} » n'est PAS le "
        "gabarit actif : seul le juriste le désigne, dans l'application "
        "(Gabarits)."
    ]


def _clean_scrub_flag(args: dict, nothing: str) -> bool:
    scrub = args.get("scrub_properties", False)
    if not isinstance(scrub, bool):
        raise ToolArgumentError(f"`scrub_properties` est vrai ou faux. {nothing}")
    return scrub


# ── Lot 2B — templatizing a stored .docx ───────────────────────────────
#
# Plan D5 (interpretation B), sub-lot 2B step 2. A finished letter already in
# a dossier becomes a firm-wide gabarit by replacing each literal of its
# matter (a name, a file number, an address) with the {{field}} the fill
# engine resolves — utils/docx_templatize, pure, all or nothing. Two tools:
#
# * preview_templatize (READ) — the engine's counts, per substitution and per
#   part, what it leaves in place, and the dossier identifiers that would
#   REMAIN once the substitutions apply (the leak scan run on the would-be
#   result). Never the document's text: counts, entry names, the dossier's
#   own identifiers and the caller's own literals.
# * create_template given `substitutions` — the same engine with EVERY
#   expected_occurrences required and exact; the result validated, scanned
#   (a residue refuses unless accepted) and stored as a NEW template. The
#   source document is only READ.
#
# The scan's identifiers are the source dossier's PLUS each substitution's
# literal: a literal the caller asked to replace that survives elsewhere —
# a footnote, a field result, docProps, or in another CASE (the engine is
# case-sensitive, the scan is not) — would print in every generated letter,
# identifier builder or not. One carve-out, stated: a literal whose words
# all sit inside a placeholder NAME of the result (« client » and
# {{client.nom}}) is not scanned — the scan reads text, and would otherwise
# flag the very field that replaced it.

_PREVIEW_NOTHING = "Aucun aperçu n'a été produit."
_SUBSTITUTION_KEYS = frozenset({"literal", "placeholder", "expected_occurrences"})


def _clean_substitutions(raw: Any, *, require_expected: bool, nothing: str
                         ) -> list:
    """The caller's substitutions as engine objects — their SHAPE only (the
    engine judges the literals and the names, :func:`docx_templatize.
    check_request`). Refusals number the entry, never quote it."""
    if not isinstance(raw, list):
        raise ToolArgumentError(
            "`substitutions` doit être une liste d'objets {literal, "
            f"placeholder, expected_occurrences}}. {nothing}")
    if not raw:
        raise ToolArgumentError(
            f"`substitutions` : au moins une substitution. {nothing}")
    if len(raw) > docx_templatize.MAX_SUBSTITUTIONS:
        raise ToolArgumentError(
            f"`substitutions` : {docx_templatize.MAX_SUBSTITUTIONS} au plus "
            f"par appel. {nothing}")
    subs = []
    for position, item in enumerate(raw, start=1):
        where = f"`substitutions` (n° {position})"
        if not isinstance(item, dict):
            raise ToolArgumentError(f"{where} doit être un objet. {nothing}")
        if set(item) - _SUBSTITUTION_KEYS:
            raise ToolArgumentError(
                f"{where} ne prend que literal, placeholder et "
                f"expected_occurrences. {nothing}")
        literal, placeholder = item.get("literal"), item.get("placeholder")
        if not isinstance(literal, str) or not literal:
            raise ToolArgumentError(
                f"{where} : `literal`, le texte à remplacer, est requis. "
                f"{nothing}")
        if not isinstance(placeholder, str) or not placeholder:
            raise ToolArgumentError(
                f"{where} : `placeholder`, le nom du champ, est requis. "
                f"{nothing}")
        expected = item.get("expected_occurrences")
        if expected is None:
            if require_expected:
                raise ToolArgumentError(
                    f"{where} : `expected_occurrences` est requis — le nombre "
                    "d'occurrences que preview_templatize a compté "
                    f"(« substituted »). {nothing}")
        elif isinstance(expected, bool) or not isinstance(expected, int):
            raise ToolArgumentError(
                f"{where} : `expected_occurrences` est un entier. {nothing}")
        subs.append(docx_templatize.Substitution(
            literal=literal, placeholder=placeholder,
            expected_occurrences=expected))
    return subs


def _scrubbed_source(data: bytes, scrub: bool, nothing: str
                     ) -> tuple[bytes, Optional[list[str]]]:
    """The core-properties scrub, BEFORE the substitutions: the engine then
    counts what the stored file will really hold (it reports a docProps
    occurrence as left in place — which the scrub would have emptied).

    The templatized path ALWAYS scrubs (the lot's design: « always applied
    here »): the scan reads only names, numbers and addresses, and a title,
    subject or description saying what the FIRST matter was about would
    otherwise ride along into every document generated for another client —
    Word shows none of it in the page the lawyer rereads."""
    if not scrub:
        return data, None
    try:
        result = scrub_core_properties(data)
    except LeakScanError as exc:
        raise ToolArgumentError(f"{exc.message} {nothing}")
    return result.data, list(result.emptied)


def _templatize_identifiers(identifiers: list, subs: list, names
                            ) -> tuple[list[str], set]:
    """``(identifiers to scan, fold keys of the literals added)`` — the
    source dossier's identifiers first (their spelling wins a tie), then each
    literal that is not one of them, minus the carve-out of the section
    comment (a literal inside one of *names*, the placeholder names of the
    result — ``validate_template(result).placeholders``)."""
    name_keys = [fold_key(n) for n in names]
    dossier_keys = {fold_key(i) for i in identifiers if isinstance(i, str)}
    extra: list[str] = []
    for sub in subs:
        key = fold_key(sub.literal)
        if not key or key in dossier_keys or any(
                fold_key(e) == key for e in extra):
            continue
        if any(words_within(key, name_key) for name_key in name_keys):
            continue
        extra.append(sub.literal)
    return [*identifiers, *extra], {fold_key(e) for e in extra}


def _templatized_residue_refusal(listing: str, scrub_hint: str,
                                 nothing: str) -> str:
    return (
        "Une fois les substitutions faites, le fichier nomme encore le dossier "
        "du document dont il est tiré, ou garde un texte que vous avez demandé "
        "de remplacer — un gabarit vaut pour tout le cabinet, et ceci "
        f"s'imprimerait dans chaque document futur : {listing}. {nothing} "
        "Ajoutez une substitution pour chacun (le remplacement respecte la "
        "casse : une variante EN MAJUSCULES demande la sienne), retirez-le "
        "dans Word s'il se trouve là où rien n'est remplacé (note de bas de "
        "page, résultat de champ — preview_templatize le montre), ou, "
        "SEULEMENT si le juriste accepte chacun d'eux, rappelez en les "
        f"listant, tels qu'écrits ici, dans accept_residual.{scrub_hint}"
    )


def _templatize_refusal(result, nothing: str) -> ToolArgumentError:
    """The engine's refusal — its blockers (a source it cannot templatize),
    then its errors (a request it cannot apply) — closed by *nothing*
    unless the engine already says nothing was written."""
    bits = []
    for blocker in result.blockers:
        where = _residue_parts(blocker.parts)
        bits.append(f"{blocker.message} ({where})" if where else blocker.message)
    bits += list(result.errors)
    text = " ".join(bits) or "La transformation en gabarit a échoué."
    if "ien n'a été" not in text:
        text = f"{text} {nothing}"
    return ToolArgumentError(
        f"{text} preview_templatize montre, pour chaque substitution, où et "
        "combien de fois son texte se trouve.",
        reason="templatize_refused",
    )


def _part_counts(counts: dict) -> list[dict]:
    """A per-part tally as rows — the package entry and its French label."""
    return [
        {"part": part, "where": (_residue_part_labels([part]) or [""])[0],
         "count": int(n)}
        for part, n in counts.items()
    ]


def _templatize_report(result) -> dict:
    """What create_template substituted — counts and field names only,
    never a literal (the result is stored for 24 h by run_write)."""
    rows = [
        {
            "index": r.index,
            "placeholder": r.placeholder,
            "classification": r.classification,
            "substituted": r.substituted,
            "in_alternate_branches": r.in_alternate_branches,
            "left_in_place": r.not_substituted,
        }
        for r in result.substitutions
    ]
    return {
        "substitution_count": len(rows),
        "substituted_total": sum(r["substituted"] for r in rows),
        "substitutions": rows,
        "rewritten_parts": _residue_part_labels(result.rewritten_parts),
    }


def _result_placeholders(validation) -> dict:
    """The would-be template's inventory, as the fill engine will read it
    (*validation*: ``validate_template`` of the would-be result)."""
    names = list(validation.placeholders)
    classification = classify_placeholders(names)
    return {
        "placeholder_count": len(names),
        "auto_count": len(classification.auto),
        "manual_count": len(classification.manual),
        "passthrough_count": len(classification.passthrough),
        "fragmented_count": len(validation.split_run_suspects),
    }


def _preview_row(report) -> dict:
    expected = report.expected
    return {
        "index": report.index,
        "placeholder": report.placeholder,
        "classification": report.classification,
        "expected_occurrences": expected,
        "substituted": report.substituted,
        "matches_expected": (None if expected is None
                             else report.substituted == expected),
        "by_part": _part_counts(report.by_part),
        "in_alternate_branches": report.in_alternate_branches,
        "in_field_results": report.in_field_results,
        "in_bound_controls": report.in_bound_controls,
        "blocked_by_markup": report.blocked_by_markup,
        "in_existing_placeholders": report.in_existing_placeholders,
        "in_non_target_parts": _part_counts(report.in_non_target_parts),
        "fallback_consistent": report.fallback_consistent,
    }


def _second_pass_errors(analysis, applied, kept: list[int],
                        known: list[str]) -> list[str]:
    """Why the preview's SECOND pass — the substitutions that found
    something, at their counted figures — could not produce the result, in
    the CALLER's numbering (the second pass numbers its own, shorter list:
    its « Substitution n° k » is not the caller's k, so none of its numbered
    errors is passed on as such).

    Dropping a substitution that replaced nothing is NOT neutral: an
    occurrence it FOUND but could not replace (cut by a non-breaking hyphen,
    inside a field result) still masked its range, so a shorter literal
    inside it — « Tremblay » in « Marie‑Ève Tremblay » — finds more once it
    is gone. create_template cannot take the dropped one (its count would be
    0), so the caller must learn the shorter literal's REAL count, under its
    own number. A text box whose copies differ was already named by the
    first pass, unless the unmasking created it."""
    # The dropped ones that FOUND something (left in place) are the only
    # ones that can have masked; an invalid or absent literal masks nothing.
    zero = [(i, r) for i, r in enumerate(analysis.substitutions)
            if r.substituted < 1]
    dropped = ([str(i + 1) for i, r in zero if r.not_substituted > 0]
               or [str(i + 1) for i, _r in zero])
    out: list[str] = []
    for position, report in enumerate(applied.substitutions):
        if position >= len(kept):
            break
        caller = kept[position]
        first = analysis.substitutions[caller]
        label = f"Substitution n° {caller + 1} ({{{{{report.placeholder}}}}})"
        if report.substituted != first.substituted:
            out.append(
                f"{label} : {report.substituted} occurrence(s) remplaçable(s) "
                "sans la ou les substitution(s) n° " + ", ".join(dropped)
                + ", qui ne remplacent rien — un texte plus long les masquait. "
                "create_template ne peut pas recevoir une substitution sans "
                "occurrence : retirez-la, puis relancez l'aperçu.")
        elif first.fallback_consistent and not report.fallback_consistent:
            out.append(
                f"{label} : sans la ou les substitution(s) n° "
                + ", ".join(dropped) + ", le texte n'apparaît pas le même "
                "nombre de fois dans les deux versions d'une zone de texte : "
                "retirez-la ou retapez la zone de texte dans Word, puis "
                "relancez l'aperçu.")
    out += [e for e in applied.errors
            if not e.startswith("Substitution n°") and e not in known]
    return out


# ── preview_templatize (READ) ───────────────────────────────────────────

def preview_templatize(args: dict) -> dict:
    """Count what create_template's substitutions would do — and what would
    remain — without writing anything. See the section comment above."""
    nothing = _PREVIEW_NOTHING
    document_id = str(args.get("document_id") or "").strip()
    subs = _clean_substitutions(args.get("substitutions"),
                                require_expected=False, nothing=nothing)
    _src, dossier_id, identifiers = _template_source(
        document_id, nothing, arg="document_id")
    data = _template_source_bytes(document_id, nothing, arg="document_id")
    # ALWAYS, as create_template does on this path: the counts are those of
    # the file as it will be stored. A scrub that cannot run (a property it
    # cannot empty, an unreadable package) is REPORTED — create_template
    # would refuse on it — and the engine still reads the file as it is.
    scrubbed: Optional[list[str]] = None
    scrub_error: Optional[str] = None
    try:
        scrubbed_doc = scrub_core_properties(data)
    except LeakScanError as exc:
        scrub_error = str(exc)
    else:
        data, scrubbed = scrubbed_doc.data, list(scrubbed_doc.emptied)

    analysis = docx_templatize.analyse(data, subs)
    errors = ([scrub_error] if scrub_error else []) + list(analysis.errors)
    warnings = list(analysis.warnings)
    # The would-be result: the substitutions that FOUND something, each at
    # its own count (a caller's wrong expectation is already in `errors`) —
    # the only list create_template can take, expected_occurrences being
    # ≥ 1. None found anything → the file is what it is now.
    after: Optional[bytes] = None
    if not analysis.blockers:
        kept = [i for i, report in enumerate(analysis.substitutions)
                if report.substituted >= 1]
        applicable = [
            docx_templatize.Substitution(
                literal=subs[i].literal, placeholder=subs[i].placeholder,
                expected_occurrences=analysis.substitutions[i].substituted)
            for i in kept
        ]
        if not applicable:
            after = data
        else:
            applied = docx_templatize.templatize(data, applicable)
            if applied.data is not None:
                after = applied.data
            else:
                errors += _second_pass_errors(analysis, applied, kept, errors)
                errors.append(
                    "Le gabarit résultant n'a pas pu être produit : ce qui "
                    "resterait du dossier n'est pas contrôlé tant que les "
                    "erreurs ci-dessus demeurent.")

    leak_scan: Optional[dict] = None
    validation = validate_template(after) if after is not None else None
    if validation is not None:
        scan_ids, literal_keys = _templatize_identifiers(
            identifiers, subs, validation.placeholders)
        try:
            scan = scan_identifiers(after, scan_ids)
        except LeakScanError as exc:
            errors.append(str(exc))
        else:
            leak_scan = {
                "residues": [
                    {"identifier": r.identifier, "count": r.count,
                     "where": _residue_part_labels(r.parts),
                     "origin": ("substitution"
                                if fold_key(r.identifier) in literal_keys
                                else "dossier")}
                    for r in scan.residues
                ],
                "skipped": len(scan.skipped),
                "parts_scanned": len(scan.parts_scanned),
            }
            warnings += [
                f"« {r.identifier} » resterait dans le gabarit ({r.count} "
                f"fois : {_residue_parts(r.parts)}) : il s'imprimerait dans "
                "chaque document tiré de ce gabarit."
                for r in scan.residues
            ]
    ready = bool(
        not analysis.blockers and not errors and subs
        and all(r.substituted >= 1 for r in analysis.substitutions)
        and leak_scan is not None and not leak_scan["residues"]
    )
    return {
        "document_id": document_id,
        "dossier_id": dossier_id,
        "source_blockers": [
            {"code": b.code, "message": b.message,
             "where": _residue_part_labels(b.parts)}
            for b in analysis.blockers
        ],
        "substitutions": [_preview_row(r) for r in analysis.substitutions],
        "result_placeholders": (
            _result_placeholders(validation) if validation is not None
            else None),
        "leak_scan": leak_scan,
        "scrubbed_properties": scrubbed,
        "ready_to_create": ready,
        "errors": errors,
        "warnings": warnings,
    }


# ── create_template ─────────────────────────────────────────────────────

def create_template(args: dict) -> dict:
    return run_write("create_template", args,
                     lambda: _create_template_impl(args))


def _create_template_impl(args: dict) -> dict:
    nothing = _NOTHING_CREATED
    source_id = str(args.get("source_document_id") or "").strip()
    name = _clean_entity_text(args.get("name") or "", "name",
                              limit=doc_template_model.NAME_MAX)
    if not name:
        raise ToolArgumentError(
            f"`name` est requis : le nom du nouveau gabarit. {nothing}")
    description = _clean_entity_text(
        args.get("description") or "", "description",
        limit=doc_template_model.DESCRIPTION_MAX)
    category = args.get("category")
    if category not in doc_template_model.VALID_CATEGORIES:
        raise ToolArgumentError(f"{_TEMPLATE_CATEGORY_REFUSED} {nothing}")
    kind = args.get("kind") or "gabarit"
    if kind not in doc_template_model.VALID_KINDS:
        raise ToolArgumentError(f"`kind` : valeur hors vocabulaire. {nothing}")
    accept = _clean_accept_residual(args.get("accept_residual"), nothing)
    scrub = _clean_scrub_flag(args, nothing)
    # Lot 2B: substitutions → the TEMPLATIZED path (interpretation B). The
    # request is judged whole before a byte is downloaded — every
    # expected_occurrences present and in range, every literal and name valid.
    subs = None
    if args.get("substitutions") is not None:
        subs = _clean_substitutions(args.get("substitutions"),
                                    require_expected=True, nothing=nothing)
        request_errors = docx_templatize.check_request(subs)
        if request_errors:
            raise ToolArgumentError(
                f"{' '.join(request_errors)} {nothing}",
                reason="templatize_refused")
        # A templatized copy ALWAYS has its core properties emptied (see
        # _scrubbed_source) — an explicit « false » is refused, never
        # silently overridden.
        if args.get("scrub_properties") is False:
            raise ToolArgumentError(
                "`scrub_properties` : un gabarit transformé a TOUJOURS ses "
                "propriétés de document (titre, sujet, auteur, dernier "
                "modificateur, description) effacées — omettez ce paramètre. "
                f"{nothing}")
        scrub = True

    # Everything judged before the template model is reached — in the
    # order that downloads nothing a cheaper check would have refused.
    src, dossier_id, identifiers = _template_source(source_id, nothing)
    # The NAME prints into the name of every document generated from the
    # template: on the templatized path it is checked against the caller's
    # literals too — each one, by the caller's own account, text of the
    # first matter (no carve-out: a name holds no field).
    name_ids = (identifiers if subs is None
                else _templatize_identifiers(identifiers, subs, ())[0])
    name_accepted = _template_name_accepted(name, name_ids, accept, nothing)
    try:
        uid = storage_identity.owner_uid()      # fail closed, before the bytes
    except storage_identity.StorageIdentityUnavailable:
        raise ToolArgumentError(_STORAGE_UNAVAILABLE)
    data = _template_source_bytes(source_id, nothing)
    templatized: Optional[dict] = None
    if subs is None:
        data, scrubbed, leak, warnings = _template_file_checked(
            data, identifiers, accept, scrub=scrub, dossier_id=dossier_id,
            name_accepted=name_accepted, nothing=nothing)
    else:
        # All or nothing: the engine refuses the whole call on one count
        # that differs, one blocker, one output check; then the RESULT is
        # scanned — the source dossier's identifiers plus the literals.
        data, scrubbed = _scrubbed_source(data, scrub, nothing)
        result = docx_templatize.templatize(data, subs)
        if result.data is None:
            raise _templatize_refusal(result, nothing)
        scan_ids, _literal_keys = _templatize_identifiers(
            identifiers, subs, validate_template(result.data).placeholders)
        data, _unscrubbed, leak, warnings = _template_file_checked(
            result.data, scan_ids, accept, scrub=False, dossier_id=dossier_id,
            name_accepted=name_accepted, nothing=nothing, templatized=True,
            already_scrubbed=True)
        warnings = [*result.warnings, *warnings]
        templatized = _templatize_report(result)
    protection = _source_protection_warning(src)   # before the write

    # The template's OWN name as its file name — never the source's
    # (« Lettre à M. Tremblay.docx »), which the scan never reads.
    template, errors = doc_template_model.create_template(
        io.BytesIO(data), _neutral_template_filename(name), len(data),
        {"name": name, "description": description, "category": category,
         "kind": kind},
        uid, source_dossier_id=dossier_id,
    )
    if template is None:
        raise _model_refusal(errors, nothing)

    # ── Committed: nothing below may refuse. ───────────────────────────
    placeholders = _template_placeholders(template)
    warnings += _never_active_warning(kind)
    warnings += _special_kind_file_warnings(kind, placeholders)
    warnings += _template_file_warnings(template)
    warnings += protection
    _log_template_write(
        "template_uploaded", template_id=template.get("id"),
        dossier_id=dossier_id, source_document_id=source_id,
        placeholder_count=len(placeholders),
        warning_count=len(template.get("validation_warnings") or []),
        accepted_residue_count=(
            len(leak["accepted_residues"]) + len(name_accepted)),
        scrubbed=bool(scrubbed),
        substitution_count=(
            templatized["substitution_count"] if templatized else None),
        substituted_count=(
            templatized["substituted_total"] if templatized else None),
    )
    return {
        "created": True,
        "entity_type": "template",
        "entity": _template_row(template),
        "source_document_id": source_id,
        "leak_scan": leak,
        "scrubbed_properties": scrubbed,
        "templatized": templatized,
        "warnings": warnings,
    }


# ── update_template ─────────────────────────────────────────────────────

def update_template(args: dict) -> dict:
    return run_write("update_template", args,
                     lambda: _update_template_impl(args))


def _template_edit_payload(
    template: dict, *, mode: str, changed: list[str], warnings: list[str],
    source_document_id: Optional[str] = None, file_replaced: bool = False,
    replaced_version: Optional[int] = None, leak_scan: Optional[dict] = None,
    scrubbed: Optional[list[str]] = None, name_check: Optional[dict] = None,
) -> dict:
    return {
        "updated": True,
        "mode": mode,
        "entity_type": "template",
        "entity": _template_row(template),
        "changed_fields": changed,
        "source_document_id": source_document_id,
        "file_replaced": file_replaced,
        "replaced_version": replaced_version,
        "leak_scan": leak_scan,
        "scrubbed_properties": scrubbed,
        "name_check": name_check,
        "warnings": warnings,
    }


def _active_kind_refusal(template: dict) -> ToolArgumentError:
    """The model's rule (``ACTIVE_KIND_CHANGE_ERROR``), in the connector's
    words: the change would silently drop the lawyer's designation."""
    kind = template.get("kind") or ""
    label = doc_template_model.ACTIVE_KIND_NAMES.get(kind, kind)
    return ToolArgumentError(
        f"`kind` refusé : ce gabarit est le gabarit ACTIF des « {label} ». "
        "Changer son type lui retirerait en silence sa désignation, et "
        "l'application n'aurait plus de gabarit de ce type à remplir. Seul le "
        "juriste désigne un autre gabarit actif, dans l'application "
        "(Gabarits) — ensuite seulement le type de celui-ci peut changer. "
        f"{_NOTHING_MODIFIED}"
    )


def _update_template_impl(args: dict) -> dict:
    template_id = str(args.get("template_id") or "").strip()
    if not document_model.is_addressable_id(template_id):
        raise ToolArgumentError(_TEMPLATE_UNKNOWN)
    try:
        template = doc_template_model.get_template(template_id, strict=True)
    except doc_template_model.TemplateReadError:
        raise ToolArgumentError(f"{TEMPLATE_READ_ERROR} {_NOTHING_MODIFIED}")
    if template is None:
        raise ToolArgumentError(_TEMPLATE_UNKNOWN)
    metadata = [k for k in _TEMPLATE_METADATA_KEYS if k in args]
    file_args = [k for k in _TEMPLATE_FILE_KEYS if k in args]
    if metadata and file_args:
        raise ToolArgumentError(
            "Deux corrections distinctes, en deux appels : les métadonnées ("
            + ", ".join(f"`{k}`" for k in metadata)
            + ") ou un nouveau fichier ("
            + ", ".join(f"`{k}`" for k in file_args)
            + ") — un nouveau fichier ne change pas les métadonnées du "
            f"gabarit. {_NOTHING_MODIFIED}"
        )
    if not metadata and not file_args:
        raise ToolArgumentError(
            "Rien à corriger : nommez au moins name, description, category ou "
            "kind — ou, pour un nouveau fichier, source_document_id et "
            f"expected_version. {_NOTHING_MODIFIED}"
        )
    if metadata and "accept_residual" in args and "name" not in args:
        raise ToolArgumentError(
            "`accept_residual` ne s'applique qu'à un nouveau nom (`name`) ou "
            f"à un nouveau fichier (source_document_id). {_NOTHING_MODIFIED}"
        )
    if file_args and "source_document_id" not in args:
        raise ToolArgumentError(
            ", ".join(f"`{k}`" for k in file_args)
            + " ne s'applique qu'à un nouveau fichier : passez aussi "
            "source_document_id (le .docx du dossier) et expected_version. "
            f"{_NOTHING_MODIFIED}"
        )
    if metadata:
        return _update_template_metadata(args, template_id, template)
    return _replace_template_file(args, template_id, template)


_ALREADY_STORED = (
    "Toutes les valeurs envoyées étaient déjà enregistrées : rien n'a été "
    "modifié."
)


def _name_check_report(check) -> dict:
    """What the rename check did — ids of dossiers, the identifiers the
    lawyer accepted (the dossier's own data, echoed where it lands), never
    the name the caller sent."""
    return {
        "performed": bool(check.performed),
        "dossier_ids": list(check.dossier_ids),
        "missing_dossier_ids": list(check.missing_dossier_ids),
        "accepted": list(check.accepted),
        "unused_accept": len(check.unused_accept),
    }


def _checked_rename(template: dict, name: str, accept: list[str],
                    nothing: str) -> tuple[dict, list[str]]:
    """A RENAME against the template's source dossiers (fixups of lot 2A)
    — ``(name_check report, warnings)``, or a refusal naming each residue
    (the dossier's own data, as the creation check does), never the name.

    The model enforces the same rule on every path
    (``doc_template.update_template`` refuses a residue with a message that
    names nothing); run here first so the refusal can name what to fix and
    the result can say what was — or was not — checked."""
    try:
        check = template_names.check_rename(template, name, accept=accept)
    except template_names.NameCheckUnavailable as exc:
        raise ToolArgumentError(f"{exc.message} {nothing}", reason="template_retry")
    if check.residues:
        listed = "; ".join(
            f"« {r} »" for r in check.residues[:_RESIDUES_LISTED_MAX])
        more = len(check.residues) - _RESIDUES_LISTED_MAX
        tail = f" — et {more} autre(s)" if more > 0 else ""
        raise ToolArgumentError(
            "Le nouveau nom (`name`) reprend un identifiant du dossier dont ce "
            f"gabarit est tiré : {listed}{tail}. Ce nom s'imprimerait dans le "
            "nom de chaque document tiré de ce gabarit, pour tout client. "
            "Donnez-lui un nom neutre — ou, SEULEMENT si le juriste accepte "
            "chacun d'eux, listez-les, tels qu'écrits ici, dans "
            f"accept_residual. {nothing}",
            reason="template_residue",
        )
    warnings: list[str] = []
    if not check.performed:
        warnings.append(
            "Aucun dossier source n'est enregistré pour ce gabarit (versé dans "
            "l'application, créé avant ce contrôle, ou déclaré sans dossier "
            "source)" + (
                ", ou il n'existe plus" if check.missing_dossier_ids else "")
            + " : le nouveau nom n'a été contrôlé contre AUCUN dossier. Il "
            "s'imprime dans le nom de chaque document tiré de ce gabarit : "
            "jamais le nom d'une partie."
        )
        if accept:
            warnings.append(
                "`accept_residual` ignoré : aucun dossier source n'a été "
                "contrôlé, il n'y avait rien à accepter.")
    elif check.missing_dossier_ids:
        warnings.append(
            f"{len(check.missing_dossier_ids)} dossier(s) source enregistré(s) "
            "n'existe(nt) plus : le nom n'a été contrôlé que contre les autres."
        )
    warnings += [
        f"« {a} » reste dans le NOM du gabarit, accepté : il s'imprimera dans "
        "le nom de chaque document tiré de ce gabarit."
        for a in check.accepted
    ]
    if check.unused_accept:
        warnings.append(
            f"{len(check.unused_accept)} entrée(s) d'accept_residual ne "
            "correspondent à aucun identifiant trouvé dans le nom."
        )
    return _name_check_report(check), warnings


def _update_template_metadata(args: dict, template_id: str, template: dict) -> dict:
    nothing = _NOTHING_MODIFIED
    # EXPLICIT whitelist, presence-based: an absent key is left alone. The
    # model reads the same four keys and nothing else — no designation, no
    # path, no version can ride in.
    data: dict[str, Any] = {}
    if "name" in args:
        name = _clean_entity_text(args.get("name") or "", "name",
                                  limit=doc_template_model.NAME_MAX)
        if not name:
            raise ToolArgumentError(
                "« name » ne peut pas être vide : un gabarit porte toujours "
                f"un nom. {nothing}")
        data["name"] = name
    if "description" in args:
        data["description"] = _clean_entity_text(
            args.get("description") or "", "description",
            limit=doc_template_model.DESCRIPTION_MAX)
    if "category" in args:
        if args.get("category") not in doc_template_model.VALID_CATEGORIES:
            raise ToolArgumentError(f"{_TEMPLATE_CATEGORY_REFUSED} {nothing}")
        data["category"] = args["category"]
    if "kind" in args:
        if args.get("kind") not in doc_template_model.VALID_KINDS:
            raise ToolArgumentError(
                f"`kind` : valeur hors vocabulaire. {nothing}")
        data["kind"] = args["kind"]
    accept = _clean_accept_residual(args.get("accept_residual"), nothing)

    # What would CHANGE — the model's own comparison, so a value already
    # stored is not a change here either.
    diff = doc_template_model._changed_metadata(template, data)
    changed = [k for k in _TEMPLATE_METADATA_KEYS if k in diff]
    if not changed:
        return _template_edit_payload(
            template, mode="metadata", changed=[], warnings=[_ALREADY_STORED])
    expected = _expected_etag(
        args, template, tool="update_template", subject=_TEMPLATE_SUBJECT)
    if "kind" in changed and doc_template_model.is_active(template):
        raise _active_kind_refusal(template)
    name_check: Optional[dict] = None
    rename_warnings: list[str] = []
    if "name" in changed:
        name_check, rename_warnings = _checked_rename(
            template, data["name"], accept, nothing)
    elif accept:
        rename_warnings.append(
            "`accept_residual` ignoré : le nom n'a pas changé.")

    updated, errors, wrote = doc_template_model.update_template(
        template_id, data, expected_etag=expected, name_accept=accept)
    _raise_if_stale(
        errors, tool="update_template", subject=_TEMPLATE_SUBJECT,
        reread=lambda: doc_template_model.get_template(template_id),
    )
    if errors:
        if "kind" in data and any("gabarit actif" in e for e in errors):
            # The designation landed between the read and the commit.
            raise _active_kind_refusal(
                doc_template_model.get_template(template_id) or template)
        if doc_template_model.NAME_CHECK_UNAVAILABLE_ERROR in errors:
            raise ToolArgumentError(" ".join(errors), reason="template_retry")
        raise _model_refusal(errors, nothing)
    if not wrote:
        # Another writer stored these very values meanwhile.
        return _template_edit_payload(
            updated, mode="metadata", changed=[], warnings=[_ALREADY_STORED])

    # ── Committed: nothing below may refuse. ───────────────────────────
    warnings: list[str] = list(rename_warnings)
    if "kind" in changed:
        warnings += _never_active_warning(data["kind"])
        warnings += _special_kind_file_warnings(
            data["kind"], _template_placeholders(updated))
        if doc_template_model.is_modele(updated):
            warnings += _template_file_warnings(
                {**updated, "placeholders": _template_placeholders(updated)})
    _log_template_write(
        "template_updated", template_id=template_id, file_replaced=False,
        version=int(updated.get("version") or 1), fields_changed=changed,
        **({"name_checked": name_check["performed"],
            "accepted_residue_count": len(name_check["accepted"])}
           if name_check is not None else {}),
    )
    return _template_edit_payload(updated, mode="metadata", changed=changed,
                                  warnings=warnings, name_check=name_check)


def _template_version_moved(stored: int, expected: int) -> ToolArgumentError:
    if expected > stored:
        # No version is ever withdrawn (a restore installs N+1): a number
        # AHEAD of the stored one was never read — never « another version
        # installed since », which would send the caller hunting for a
        # write that did not happen (review of T10). A wrong argument, not
        # an outdated view: logged as such (no stale_etag reason).
        return ToolArgumentError(
            f"`expected_version` : le gabarit est à la version {stored} — "
            f"aucune version {expected} n'existe. Relisez-le (list_templates "
            "avec template_id, champ version), puis rappelez avec cette "
            f"version. {_NOTHING_MODIFIED}"
        )
    return ToolArgumentError(
        f"Le gabarit est à la version {stored}, pas {expected} : une autre "
        "version a été installée depuis votre lecture — ce fichier aurait "
        "remplacé une version que personne n'a relue. Relisez-le "
        "(list_templates avec template_id), puis rappelez avec la bonne "
        f"expected_version. {_NOTHING_MODIFIED}",
        reason="stale_etag",
    )


def _dropped_fields_warning(before: dict, after: dict) -> list[str]:
    """Fields the previous version printed that the new file no longer has
    — names of FIELDS, never values (list_templates shows them too). A
    modèle prints nothing: dropping its fields loses nothing."""
    if doc_template_model.is_modele(after):
        return []
    kept = set(_template_placeholders(after))
    dropped = [p for p in _template_placeholders(before) if p not in kept]
    if not dropped:
        return []
    shown = ", ".join(
        f"{{{{{p}}}}}" for p in dropped[:_DROPPED_FIELDS_LISTED_MAX])
    more = len(dropped) - _DROPPED_FIELDS_LISTED_MAX
    tail = f" — et {more} autre(s)" if more > 0 else ""
    return [
        f"{len(dropped)} champ(s) de la version précédente ne figurent plus "
        f"dans le nouveau fichier : {shown}{tail} — ils ne s'imprimeront plus."
    ]


def _replace_template_file(args: dict, template_id: str, template: dict) -> dict:
    nothing = _NOTHING_MODIFIED
    expected_version = args.get("expected_version")
    if (isinstance(expected_version, bool)
            or not isinstance(expected_version, int) or expected_version < 1):
        raise ToolArgumentError(
            "`expected_version` est requis pour un nouveau fichier : la "
            "version du gabarit telle que lue (list_templates, champ "
            f"version). {nothing}"
        )
    stored_version = int(template.get("version") or 1)
    if stored_version not in (expected_version, expected_version + 1):
        # Refused before any byte moves. (One version AHEAD may be this very
        # replacement, landed by a call whose answer was lost: decided once
        # the bytes are known.)
        raise _template_version_moved(stored_version, expected_version)
    # A NAMED etag is judged here, before any download (plan rule 3: the
    # answer to an outdated view is « re-read », not the first guard it
    # happens to trip); omitted, this is the etag just read, which the
    # model's transaction compares against.
    expected = _expected_etag(
        args, template, tool="update_template", subject=_TEMPLATE_SUBJECT)
    accept = _clean_accept_residual(args.get("accept_residual"), nothing)
    scrub = _clean_scrub_flag(args, nothing)
    source_id = str(args.get("source_document_id") or "").strip()
    src, dossier_id, identifiers = _template_source(source_id, nothing)
    data = _template_source_bytes(source_id, nothing)
    data, scrubbed, leak, warnings = _template_file_checked(
        data, identifiers, accept, scrub=scrub, dossier_id=dossier_id,
        name_accepted=(), nothing=nothing)
    protection = _source_protection_warning(src)   # before the write

    digest = hashlib.sha256(data).hexdigest()
    stored_sha = str(template.get("sha256") or "")
    if stored_sha and hmac.compare_digest(stored_sha, digest):
        # The file in force IS these bytes — a replacement already landed
        # (the answer of an earlier call lost), or nothing to replace: no
        # version is installed, whatever version was expected.
        warnings.append(
            "Ce fichier est identique à la version en vigueur "
            f"(v{stored_version}) : aucune nouvelle version n'a été créée."
        )
        return _template_edit_payload(
            template, mode="file", changed=[], warnings=warnings,
            source_document_id=source_id, leak_scan=leak, scrubbed=scrubbed)
    if stored_version != expected_version:
        raise _template_version_moved(stored_version, expected_version)

    # The template's own name as the new version's file name — never the
    # source document's.
    updated, errors, changed = doc_template_model.update_template(
        template_id, {}, io.BytesIO(data),
        _neutral_template_filename(template.get("name", "")), len(data),
        expected_etag=expected, expected_version=expected_version,
        source_dossier_id=dossier_id,
    )
    _raise_if_stale(
        errors, tool="update_template", subject=_TEMPLATE_SUBJECT,
        reread=lambda: doc_template_model.get_template(template_id),
    )
    if errors:
        raise _model_refusal(errors, nothing)
    if not changed:
        warnings.append(
            "Ce fichier est identique à la version en vigueur : aucune "
            "nouvelle version n'a été créée."
        )
        return _template_edit_payload(
            updated, mode="file", changed=[], warnings=warnings,
            source_document_id=source_id, leak_scan=leak, scrubbed=scrubbed)

    # ── Committed: nothing below may refuse. ───────────────────────────
    version = int(updated.get("version") or 1)
    active = doc_template_model.is_active(updated)
    if active:
        kind = updated.get("kind") or ""
        warnings.append(
            "Ce gabarit est le gabarit ACTIF des « "
            f"{doc_template_model.ACTIVE_KIND_NAMES.get(kind, kind)} » : la "
            f"version {version} s'imprime dès maintenant sur chaque document "
            "de ce type. Sa désignation n'a pas changé."
        )
    warnings.append(_kept_version_warning(updated, expected_version))
    warnings += _dropped_fields_warning(template, updated)
    warnings += _special_kind_file_warnings(
        updated.get("kind") or "gabarit", _template_placeholders(updated),
        active_kept_version=expected_version if active else None)
    warnings += _template_file_warnings(updated)
    warnings += protection
    _log_template_write(
        "template_updated", template_id=template_id, file_replaced=True,
        version=version, dossier_id=dossier_id, source_document_id=source_id,
        accepted_residue_count=len(leak["accepted_residues"]),
        scrubbed=bool(scrubbed),
    )
    return _template_edit_payload(
        updated, mode="file", changed=["file"], warnings=warnings,
        source_document_id=source_id, file_replaced=True,
        replaced_version=expected_version, leak_scan=leak, scrubbed=scrubbed)


# ════════════════════════════════════════════════════════════════════════
# ACCOUNTING — lot 5b (plan D1, D2, D14, D16); athena:write since 2026-10-05
# ════════════════════════════════════════════════════════════════════════
#
# Six tools over the two registers, every one through services/comptabilite —
# the door routes/trust.py and routes/admin_ledger.py use — never a model
# writer directly (a derived reach test,
# tests/test_mcp_accounting.py::test_only_the_accounting_tools_reach_a_register_writer,
# pins that no OTHER tool reaches one). The rules stay the MODELS': the lock floor, the Montréal
# clock, arts. 57/58/59, the provision refusal, the ONE transaction of a fee
# payment and of an encaissement's payment. What a handler adds is what it
# always adds: it resolves every id first, strictly (an unreadable register
# REFUSES — never « absent », never « unlocked »), refuses in French naming
# the field before the model is reached, and builds each model payload key
# by key, never from **args.
#
# Nothing here is DAV-exposed (neither register, nor an invoice), so no CTag
# is bumped, and none of these payloads declares ctag_bumped/dav_synced.
# No payload ever carries an account's transit or number, nor a receipt's
# storage path (a payment credential, a capability) — tests/
# test_mcp_accounting sweeps every real payload for them.

_REGISTER_LABELS = {"trust": "fidéicommis", "admin": "administration"}
# Rows read per administration account for one get_admin_ledger window. A
# window holding more is REFUSED (narrow it): the model reads ascending, so
# a cut window would silently lose its NEWEST rows — the very ones listed.
_ADMIN_WINDOW_ROWS = 2000
_ACCOUNTING_UNREADABLE = (
    "Le registre est illisible pour le moment : rien n'a été inscrit. "
    "Réessayez dans un instant avec la MÊME idempotency_key."
)
_ADMIN_SUBJECT = "Cette écriture d'administration a changé"
# reverse_register_entry accepts no expected_etag: it compares against its
# OWN read, and its stale refusal names the read tools of each register.
_REVERSAL_SUBJECTS = {"trust": "Cette écriture du fidéicommis a changé",
                      "admin": _ADMIN_SUBJECT}
_REVERSAL_READERS = {"trust": ("list_trust_transactions",),
                     "admin": ("get_admin_ledger",)}
_REPLAY_WARNING = (
    "Rejeu : cette réponse est celle du premier appel fait sous cette "
    "idempotency_key — rien n'a été inscrit de nouveau. Les états « avant » "
    "ne sont pas redonnés (status_before : null) et les soldes ont pu bouger "
    "depuis : relisez le registre (list_trust_transactions, "
    "get_admin_ledger) et la facture (get_invoice) pour l'état actuel."
)
# The lock reasons of models.admin_ledger._entry_lock_reason, and the way
# out each leaves (update_admin_entry refuses them all).
_ADMIN_LOCK_ADVICE = {
    "période_verrouillée": (
        "elle est datée dans une période déjà conciliée"
    ),
    "écriture_verrouillée": (
        "elle est compensée, annulée ou membre d'une contre-passation"
    ),
    "écriture_liée_facture": (
        "elle est liée à une facture (un encaissement) — sa contre-passation "
        "réduit d'autant le paiement enregistré sur la facture"
    ),
    "écriture_liée_fideicommis": (
        "c'est la recette d'un paiement d'honoraires du fidéicommis — elle se "
        "contre-passe avec lui : reverse_register_entry, register « trust », "
        "sur l'écriture du fidéicommis"
    ),
    "paiement_carte_indivisible": (
        "c'est une jambe d'un paiement de carte — les deux jambes se "
        "contre-passent ensemble"
    ),
}


def _register_money(row: dict, key: str, cents: Any) -> None:
    _money(row, key, cents)


def _trust_register_row(e: dict) -> dict:
    """A trust entry as the accounting tools emit it — never a bank number."""
    row: dict[str, Any] = {
        "id": e.get("id", "") or "",
        "dossier_id": e.get("dossier_id") or "",
        "account_id": e.get("account_id") or "",
        "sequence": int(e.get("sequence") or 0),
        "date": date_str(_as_utc(e.get("date"))),
        "direction": e.get("direction", "") or "",
        "purpose": e.get("purpose", "") or "",
        "method": e.get("method", "") or "",
        "status": e.get("status", "") or "",
        "cleared_date": date_str(_as_utc(e.get("cleared_date"))),
        "counterparty": e.get("counterparty", "") or "",
        "client_id": e.get("client_id") or "",
        "client_name": e.get("client_name", "") or "",
        "file_number": e.get("dossier_file_number", "") or "",
        "reference": e.get("reference", "") or "",
        "description": e.get("description", "") or "",
        "invoice_id": e.get("invoice_id") or "",
        "reverses_id": e.get("reverses_id") or "",
        "reversed_by_id": e.get("reversed_by_id") or "",
        "related_transaction_id": e.get("related_transaction_id") or "",
        "balance_after_account_cents": int(e.get("balance_after_account") or 0),
        "balance_after_client_cents": int(e.get("balance_after_client") or 0),
        "created_via": e.get("created_via", "") or "",
        "updated_via": e.get("updated_via", "") or "",
        "cleared_via": e.get("cleared_via", "") or "",
        "etag": concurrency.etag_of(e),
    }
    _register_money(row, "amount", e.get("amount", 0))
    return row


def _admin_register_row(e: dict) -> dict:
    """An administration entry as the accounting tools emit it — never a
    bank number, never its receipt's storage path (only whether it has
    one)."""
    kind = e.get("kind", "") or ""
    row: dict[str, Any] = {
        "id": e.get("id", "") or "",
        "dossier_id": e.get("dossier_id") or "",
        "account_id": e.get("account_id") or "",
        "sequence": int(e.get("sequence") or 0),
        "date": date_str(_as_utc(e.get("date"))),
        "kind": kind,
        "kind_label": comptabilite_service.ADMIN_KIND_LABELS.get(kind, kind),
        "direction": e.get("direction", "") or "",
        "status": e.get("status", "") or "",
        "cleared_date": date_str(_as_utc(e.get("cleared_date"))),
        "category": e.get("category") or "",
        "counterparty": e.get("counterparty", "") or "",
        "description": e.get("description", "") or "",
        "reference": e.get("reference", "") or "",
        "supplier_invoice_ref": e.get("supplier_invoice_ref", "") or "",
        "method": e.get("method", "") or "",
        "dossier_file_number": e.get("dossier_file_number", "") or "",
        "invoice_id": e.get("invoice_id") or "",
        "invoice_number": e.get("invoice_number", "") or "",
        "trust_transaction_id": e.get("trust_transaction_id") or "",
        "reverses_id": e.get("reverses_id") or "",
        "reversed_by_id": e.get("reversed_by_id") or "",
        "related_transaction_id": e.get("related_transaction_id") or "",
        "transfer_purpose": e.get("transfer_purpose") or "",
        "has_receipt": bool(e.get("receipt_storage_path")),
        "revisions_count": len(e.get("revisions") or []),
        "created_via": e.get("created_via", "") or "",
        "updated_via": e.get("updated_via", "") or "",
        "cleared_via": e.get("cleared_via", "") or "",
        "etag": concurrency.etag_of(e),
    }
    for key, field in (("amount", "amount"), ("net_amount", "net_amount"),
                       ("gst_amount", "gst_amount"), ("qst_amount", "qst_amount")):
        _register_money(row, key, e.get(field, 0))
    return row


def _invoice_block(block: Optional[dict]) -> Optional[dict]:
    """The service's ``invoice_payment_block`` in the connector's money
    convention — ``None`` when no invoice was touched."""
    if not block:
        return None
    out: dict[str, Any] = {
        "id": block.get("id") or "",
        "invoice_number": block.get("invoice_number") or "",
        "status_before": block.get("status_before"),
        "status_after": block.get("status_after") or "",
        "paid_in_full": bool(block.get("paid_in_full")),
    }
    _register_money(out, "amount_paid", block.get("amount_paid", 0))
    _register_money(out, "balance", block.get("balance", 0))
    return out


def _client_balance(balance: Optional[dict]) -> Optional[dict]:
    if not balance:
        return None
    out: dict[str, Any] = {}
    _register_money(out, "book", balance.get("book", 0))
    _register_money(out, "cleared", balance.get("cleared", 0))
    return out


def _raise_register_refusal(report: dict) -> None:
    """A service refusal as the tool's refusal — the models' French text,
    verbatim (it names the field or the rule, never content). An UNKNOWN
    outcome keeps the idempotency claim (``keep_claim``): the write may
    stand, so a same-key retry must be refused until the caller re-reads."""
    errors = [str(e) for e in (report.get("errors") or []) if str(e).strip()]
    message = "; ".join(errors) or "Opération refusée : rien n'a été inscrit."
    if report.get("reason") == comptabilite_service.OUTCOME_UNCERTAIN_REASON:
        raise ToolArgumentError(
            message + " Cet appel reste tenu pour EN COURS : relisez le "
            "registre (list_trust_transactions ou get_admin_ledger) avant "
            "tout nouvel appel, et ne réessayez qu'avec la MÊME "
            "idempotency_key — jamais une nouvelle.",
            reason="accounting_outcome_uncertain", keep_claim=True,
        )
    raise ToolArgumentError(message, reason="accounting_refused")


def _read_register_entry(register: str, tx_id: str) -> dict:
    """One entry, read STRICTLY — an unreadable register refuses, an absent
    entry is named."""
    if not document_model.is_addressable_id(tx_id):
        raise ToolArgumentError(
            f"Écriture introuvable au registre {_REGISTER_LABELS[register]}. "
            "Prenez son identifiant dans list_trust_transactions (fidéicommis) "
            "ou get_admin_ledger (administration)."
        )
    try:
        entry = comptabilite_service.lire_ecriture(register, tx_id)
    except Exception:
        log_unexpected("mcp accounting: register entry unreadable",
                       register=register)
        raise ToolArgumentError(_ACCOUNTING_UNREADABLE,
                                reason="accounting_refused")
    if entry is None:
        raise ToolArgumentError(
            f"Écriture introuvable au registre {_REGISTER_LABELS[register]} : "
            f"{tx_id}. Prenez son identifiant dans list_trust_transactions "
            "(fidéicommis) ou get_admin_ledger (administration)."
        )
    return entry


def _lock_floor(register: str, account_id: str):
    try:
        return comptabilite_service.plancher_conciliation(register, account_id)
    except Exception:
        log_unexpected("mcp accounting: lock floor unreadable", register=register)
        raise ToolArgumentError(_ACCOUNTING_UNREADABLE,
                                reason="accounting_refused")


def _register_text(args: dict, key: str, limit: int) -> str:
    return _clean_entity_text(str(args.get(key) or ""), key, limit)


def _not_future(day: datetime, key: str) -> None:
    if day.date() > deadlines.today_mtl():
        raise ToolArgumentError(
            f"`{key}` est dans le futur : un registre consigne ce qui est "
            "arrivé, à la date où c'est arrivé (Montréal)."
        )


def _refuse_foreign_args(args: dict, allowed: set, what: str) -> None:
    """A tool argument that does not apply to this call is REFUSED, never
    ignored: silently dropping it would answer a question the caller did
    not ask."""
    extra = sorted(k for k in args if k not in allowed)
    if extra:
        raise ToolArgumentError(
            ", ".join(f"`{k}`" for k in extra)
            + f" ne s'applique pas à {what} : retirez-le."
        )


def _fee_payee(given: str, method: str) -> tuple[str, Optional[str]]:
    """The payee of a fee payment (D23, art. 58): the lawyer or his firm, as
    the firm profile names them — the MODEL's list
    (``models/fee_payment.fee_payees``, through the service), repeated here
    so a refusal names the argument. Returns ``(payee, warning)``: omitted,
    the model's default for *method* (``default_fee_payee`` — the LAWYER on
    a chèque, art. 58 drawing a fee cheque « à l'ordre de l'avocat »; the
    firm on a virement), said in a warning; given, it must name one of them
    — stored as the profile spells it, never as typed."""
    payees = comptabilite_service.beneficiaires_honoraires()
    if not payees:
        raise ToolArgumentError(
            "Le profil du cabinet (Paramètres) ne nomme ni l'avocat ni le "
            "cabinet : un paiement d'honoraires, qui ne se fait qu'au profit "
            "de l'un ou de l'autre (art. 58), ne peut désigner son "
            "bénéficiaire. Rien n'a été inscrit.", reason="accounting_refused")
    if not given:
        payee = comptabilite_service.beneficiaire_honoraires_par_defaut(method) or payees[0]
        return payee, (f"Bénéficiaire inscrit par défaut : « {payee} », "
                       "tel que le nomme le profil du cabinet.")
    payee = comptabilite_service.beneficiaire_honoraires(given, payees)
    if payee is None:
        raise ToolArgumentError(
            "`counterparty` d'un paiement d'honoraires ne peut être que "
            + " ou ".join(f"« {name} »" for name in payees)
            + " — l'avocat ou son cabinet, tels que les nomme le profil du "
            "cabinet (art. 58 : chèque à l'ordre de l'avocat, ou virement à "
            "un compte qui n'est pas en fidéicommis). Omis, c'est l'avocat "
            "sur un chèque, le cabinet sur un virement. Rien n'a été inscrit.",
            reason="accounting_refused")
    return payee, None


# ── get_admin_ledger (READ, athena:read since 2026-10-05) ───────────────


def _admin_account_row(a: dict) -> dict:
    """An administration account — its name and institution, NEVER its
    transit nor its number (the get_trust_snapshot rule)."""
    row: dict[str, Any] = {
        "id": a.get("id", "") or "",
        "name": a.get("name", "") or "",
        "institution": a.get("institution", "") or "",
        "account_type": a.get("account_type", "") or "",
        "status": a.get("status", "") or "",
        "balance_label": a.get("balance_label", "") or "Solde",
        "lock_floor": date_str(_as_utc(a.get("lock_floor"))),
        "last_reconciliation_date": date_str(_as_utc(a.get("last_reconciliation_date"))),
        "never_reconciled": bool(a.get("never_reconciled")),
        "reconciliation_overdue": bool(a.get("reconciliation_overdue")),
    }
    _register_money(row, "balance", a.get("display_balance", 0))
    _register_money(row, "ledger_balance", a.get("ledger_balance", 0))
    return row


def _admin_ledger_row(e: dict, lock_reason: Optional[str],
                      balance_after: Optional[int]) -> dict:
    row = _admin_register_row(e)
    row.update(_stamps(e))
    row["locked"] = lock_reason is not None
    row["lock_reason"] = lock_reason
    # The READ rows only (2026-11-10): the shared register row also feeds
    # the accounting writes' results, whose shipped shape a replay keeps.
    row["receipt"] = _receipt_meta(e)
    if balance_after is None:
        row["balance_after_cents"] = None
        row["balance_after_display"] = None
    else:
        _register_money(row, "balance_after", balance_after)
    return row


def get_admin_ledger(args: dict) -> dict:
    today = deadlines.today_mtl()
    date_to = (_parse_iso_date(args["date_to"], "date_to")
               if args.get("date_to") else today)
    date_from = (_parse_iso_date(args["date_from"], "date_from")
                 if args.get("date_from")
                 else date_to - timedelta(days=ADMIN_LEDGER_WINDOW_DAYS))
    if date_from > date_to:
        raise ToolArgumentError("`date_from` est postérieure à `date_to`.")
    limit = _limit_arg(args, 25)
    kind = args.get("kind")
    status = args.get("status")
    category = args.get("category")
    filtered = bool(kind or status or category)
    try:
        snap = comptabilite_service.instantane_administration()
    except Exception:
        log_unexpected("mcp accounting: administration accounts unreadable")
        raise ToolArgumentError(
            "Le registre d'administration est illisible pour le moment. "
            "Réessayez dans un instant.")
    accounts = list(snap.get("accounts") or [])
    account_id = (args.get("account_id") or "").strip() or None
    targets = accounts
    if account_id:
        targets = [a for a in accounts if a.get("id") == account_id]
        if not targets:
            raise ToolArgumentError(
                f"Compte d'administration introuvable : {account_id}. Omettez "
                "`account_id` : `accounts` les liste tous.")
    df = datetime(date_from.year, date_from.month, date_from.day, tzinfo=timezone.utc)
    dt = datetime(date_to.year, date_to.month, date_to.day, tzinfo=timezone.utc)
    warnings: list[str] = []
    opening: Optional[int] = None
    rows: list[tuple] = []
    for account in targets:
        aid = account.get("id", "")
        try:
            window, cut = comptabilite_service.registre_administration(
                aid, df, dt, limit=_ADMIN_WINDOW_ROWS)
        except Exception:
            log_unexpected("mcp accounting: administration register unreadable")
            raise ToolArgumentError(
                "Le registre d'administration est illisible pour le moment. "
                "Réessayez dans un instant.")
        if cut:
            raise ToolArgumentError(
                f"La fenêtre compte plus de {_ADMIN_WINDOW_ROWS} écritures pour "
                f"le compte {aid} : resserrez `date_from` / `date_to`.")
        balances: list = [None] * len(window)
        if account_id and not filtered:
            try:
                opening, _prior = comptabilite_service.solde_reporte_administration(
                    aid, df)
                balances = comptabilite_service.soldes_courants(window, opening)
            except Exception:
                log_unexpected("mcp accounting: opening balance unreadable")
                opening = None
                warnings.append(
                    "Le solde reporté n'a pas pu être calculé : les soldes "
                    "courants sont omis (null).")
        floor = account.get("lock_floor")
        for entry, balance in zip(window, balances):
            if kind and entry.get("kind") != kind:
                continue
            if status and entry.get("status") != status:
                continue
            if category and entry.get("category") != category:
                continue
            reason = comptabilite_service.motif_verrou_administration(entry, floor)
            rows.append((entry, reason, balance))
    rows.sort(key=lambda t: (
        _as_utc(t[0].get("date")) or _UTC_MIN, int(t[0].get("sequence") or 0),
        t[0].get("account_id") or ""), reverse=True)
    page = rows[:limit]
    payload: dict[str, Any] = {
        "accounts": [_admin_account_row(a) for a in accounts],
        "reconciliation_overdue": bool(snap.get("reconciliation_overdue")),
        "account_id": account_id,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "transactions": [_admin_ledger_row(e, r, b) for e, r, b in page],
        "count": len(page),
        "truncated": len(rows) > limit,
        "warnings": warnings,
    }
    if opening is None:
        payload["opening_balance_cents"] = None
        payload["opening_balance_display"] = None
    else:
        _register_money(payload, "opening_balance", opening)
    return payload


# ── get_admin_receipt (READ, 2026-11-10) ────────────────────────────────
# An administration entry's pièce justificative, CONSULTED: a PDF's text
# (get_document_text's window and paging), an email's text (.eml through
# utils/email_text, .msg through utils/msg_text — headers, body, the text of
# its PDF attachments), a JPEG or PNG photo as the IMAGE itself, reduced
# (utils/receipt_image; an MCP image item beside the JSON, never inside it —
# mcp/tools.split_image). Never a link, never a storage path. A TIFF, an
# over-cap photo, an unreadable file: name, type and size, and a French
# reason. The bytes are read through the model's bounded reader
# (admin_ledger.get_receipt_bytes: the stored size checked before any byte,
# the MD5 after). Writes nothing — not even a missing digest.

_RECEIPT_TEXT_TYPES = frozenset({
    "application/pdf", "message/rfc822", "application/vnd.ms-outlook",
})
_RECEIPT_IMAGE_TYPES = frozenset({"image/jpeg", "image/png"})
_RECEIPT_UNREADABLE_FR = {
    "unsupported_type": (
        "Une pièce TIFF ne se transmet pas à Claude : consultez-la dans "
        "l'application."),
    "image_unsupported": (
        "Cette photo n'est pas d'un format transmissible (JPEG de base ou "
        "progressif, ou PNG) : consultez-la dans l'application."),
    "image_too_large": (
        "Cette image est trop grande pour être transmise, même réduite : "
        "consultez-la dans l'application."),
    "image_invalid": (
        "Cette image ne se lit pas : consultez-la dans l'application."),
    "too_large": (
        "Cette pièce dépasse le plafond de lecture : consultez-la dans "
        "l'application."),
    "encrypted": (
        "Ce PDF est chiffré (protégé par mot de passe) : consultez-le dans "
        "l'application."),
    "invalid_pdf": (
        "Ce fichier ne se lit pas comme un PDF valide : consultez-le dans "
        "l'application."),
    "invalid_email": (
        "Ce courriel ne se lit pas : consultez-le dans l'application."),
    "invalid_msg": (
        "Ce fichier Outlook (.msg) ne se lit pas : consultez-le dans "
        "l'application."),
    "download_failed": (
        "La pièce n'a pas pu être lue depuis le stockage. Réessayez ; si "
        "l'erreur persiste, consultez-la dans l'application."),
    "receipt_changed": (
        "Le fichier stocké n'a pas l'empreinte que l'écriture enregistre : "
        "consultez la pièce dans l'application."),
    "no_receipt": "Cette écriture ne porte aucune pièce justificative.",
}


def _receipt_unreadable(base: dict, reason: str) -> dict:
    return {**base, "content_kind": "none", "reason": reason,
            "message": _RECEIPT_UNREADABLE_FR.get(
                reason, _RECEIPT_UNREADABLE_FR["download_failed"])}


def _email_payload(mail: "email_text.EmailText") -> dict:
    return {
        "headers": dict(mail.headers),
        "body": mail.body,
        "attachments": [
            {"filename": a.filename, "content_type": a.content_type,
             "size_bytes": a.size_bytes, "text_included": a.text_included}
            for a in mail.attachments
        ],
        "attachment_texts": [
            {"filename": name, "text": text}
            for name, text in mail.attachment_texts
        ],
        "truncated": mail.truncated,
        "warnings": list(mail.warnings),
    }


def _receipt_copy_document_id(entry: dict) -> Optional[str]:
    """The copy of the CURRENT receipt filed in the entry's dossier, if any
    — display only, failing open to ``None`` (the service's own rule)."""
    state = pieces_service.etat_des_copies(entry)
    current = (state or {}).get("courante") or {}
    return current.get("id") or None


def get_admin_receipt(args: dict) -> dict:
    tx_id = str(args.get("tx_id") or "").strip()
    first, last = _parse_page_range(args)
    if not document_model.is_addressable_id(tx_id):
        return {"found": False, "tx_id": tx_id}
    try:
        entry = comptabilite_service.lire_ecriture("admin", tx_id)
    except Exception:
        log_unexpected("mcp: receipt entry unreadable", exc_info=False)
        raise ToolArgumentError(_RECEIPT_ENTRY_UNREADABLE,
                                reason="accounting_refused")
    if entry is None:
        return {"found": False, "tx_id": tx_id}
    entry.setdefault("id", tx_id)
    receipt = _receipt_meta(entry)
    base = {
        "found": True,
        "tx_id": tx_id,
        "entry": _admin_register_row(entry),
        "has_receipt": receipt is not None,
        "receipt": receipt,
    }
    if receipt is None:
        return base
    base["dossier_copy_document_id"] = _receipt_copy_document_id(entry)
    file_type = receipt["file_type"]
    if file_type not in _RECEIPT_TEXT_TYPES | _RECEIPT_IMAGE_TYPES:
        return _receipt_unreadable(base, "unsupported_type")
    data, reason = comptabilite_service.octets_piece(entry)
    if data is None:
        return _receipt_unreadable(base, reason)
    if receipt["md5_base64"] is None:
        # A receipt attached before the entry kept its digest: the MD5 of
        # the bytes just read — its object's own, the one begin_upload's
        # replaces_receipt_md5 must name to replace it (the ledger's row
        # shows null). An integrity digest, not a security hash.
        receipt["md5_base64"] = base64.b64encode(
            hashlib.md5(data, usedforsecurity=False).digest()).decode("ascii")

    if file_type == "application/pdf":
        result = pdf_text.extract_pdf_pages(
            data, first_page=first, last_page=last,
            char_cap=DOCUMENT_TEXT_MAX_CHARS)
        if not result.readable:
            return _receipt_unreadable(base, result.reason)
        return {**base, "content_kind": "text",
                "pdf": _pdf_pages_payload(result), "email": None}
    if file_type in ("message/rfc822", "application/vnd.ms-outlook"):
        reader = (email_text.extract_eml if file_type == "message/rfc822"
                  else msg_text.extract_msg)
        try:
            mail = reader(data, char_cap=DOCUMENT_TEXT_MAX_CHARS)
        except pdf_text.DocumentTextError as exc:
            return _receipt_unreadable(base, exc.reason)
        return {**base, "content_kind": "text", "pdf": None,
                "email": _email_payload(mail)}
    # A JPEG or PNG photo: reduced, handed over as the image itself.
    try:
        image = receipt_image.prepare_for_claude(data, file_type)
    except receipt_image.ImageRefused as exc:
        return _receipt_unreadable(base, exc.reason)
    return {
        **base,
        "content_kind": "image",
        "image": {"mime_type": image.mime_type, "width": image.width,
                  "height": image.height, "source_width": image.source_width,
                  "source_height": image.source_height,
                  "size_bytes": len(image.data)},
        IMAGE_RESULT_KEY: ImageAttachment(image.mime_type, image.data),
    }


# ── get_financial_statements (READ) ─────────────────────────────────────
# The « Finances » page's statements for a series of periods, from ONE
# snapshot (services/financial_statements.build_series). Every figure,
# label, row and key is models/financial_statements.present's: this handler
# only shapes it — money as the cents / display pair, a point's ids and
# refs capped with `truncated`. A section that could not be computed keeps
# its French « indisponible » reason; only a snapshot that read NOTHING is
# refused (the service has logged each failed collection).


def _statement_values(values: list) -> dict:
    return {"values_cents": [None if v is None else int(v) for v in values],
            "values_display": [None if v is None else format_cents(v) for v in values]}


def _statement_nmoney(out: dict, key: str, cents: Optional[int]) -> None:
    if cents is None:
        out[f"{key}_cents"] = None
        out[f"{key}_display"] = None
    else:
        _money(out, key, cents)


def _statement_point(point: dict) -> dict:
    cap = STATEMENT_POINT_REFS_MAX
    out = {"key": point["key"], "label": point["label"], "count": point["count"],
           "ids": list(point["ids"][:cap]), "refs": list(point["refs"][:cap]),
           "truncated": len(point["ids"]) > cap or len(point["refs"]) > cap}
    _statement_nmoney(out, "amount", point["amount"])
    _statement_nmoney(out, "measured_gap", point["contribution"])
    return out


def _statement_period(st, sections: list) -> dict:
    view = fs_model.present(st)
    kpis = []
    for kpi in view["kpis"]:
        row = {"key": kpi["key"], "label": kpi["label"]}
        _statement_nmoney(row, "value", kpi["value"])
        kpis.append(row)
    return {
        "period": st.period.slug,
        "kind": st.period.kind,
        "label": view["period_label"],
        "span": view["span"],
        "start": st.period.start.isoformat(),
        "end": st.period.end.isoformat(),
        "as_of": st.as_of.isoformat(),
        "in_progress": st.in_progress,
        "as_of_line": view["as_of_line"],
        "kpis": kpis,
        "sections": [
            {"key": s["key"], "title": s["title"], "columns": list(s["columns"]),
             "unavailable": s["unavailable"], "notes": list(s["notes"]),
             "rows": [{"key": r["key"], "label": r["label"], "level": r["level"],
                       "style": r["style"], "note": r["note"],
                       **_statement_values(r["values"])} for r in s["rows"]]}
            for s in view["sections"] if s["key"] in sections],
        "points": [_statement_point(p) for p in st.points],
        "points_incomplete": list(st.points_unchecked),
    }


def get_financial_statements(args: dict) -> dict:
    today = deadlines.today_mtl()
    chosen: list = []
    for slug in args.get("periods") or []:
        period, refusal = periods.parse_period(
            slug, today=today, books_start=fs_model.BOOKS_START)
        if period is None:
            raise ToolArgumentError(f"Période « {slug} » : {refusal}")
        if period in chosen:
            raise ToolArgumentError(f"La période « {slug} » est demandée deux fois.")
        chosen.append(period)
    if not chosen:
        raise ToolArgumentError("Indiquez au moins une période dans `periods`.")
    sections = list(args.get("sections") or fs_model.SECTION_TITLES)
    if len(set(sections)) != len(sections):
        raise ToolArgumentError("Une section est demandée deux fois dans `sections`.")
    statements, snapshot = statements_service.build_series(
        chosen, today=today, now=deadlines.now_utc())
    if set(fs_model.COLLECTIONS) <= set(snapshot.failures):
        raise ToolArgumentError(
            "Les états financiers sont illisibles pour le moment. Réessayez "
            "dans un instant.")
    first = statements[0]
    # The lock floors are the snapshot's: the same for every period.
    accounts = {a["id"]: a for a in snapshot.admin_accounts or []}
    reconciliations = []
    if first.floors is not None:
        # The page's order: by name, then id.
        for aid in sorted(first.floors,
                          key=lambda a: (accounts.get(a, {}).get("name") or "", a)):
            day = first.floors[aid]
            reconciliations.append({
                "account_id": aid,
                "name": str(accounts.get(aid, {}).get("name") or aid),
                "reconciled_through": day.isoformat() if day else None})
    return {
        "computed_at": iso_mtl(first.now),
        "books_start": fs_model.BOOKS_START.isoformat(),
        "reconciliations": reconciliations,
        "reconciliations_unavailable": (
            first.floors_error if first.floors is None else ""),
        "periods": [_statement_period(st, sections) for st in statements],
    }


# ── get_courrier_connexion (read) ───────────────────────────────────────


def get_courrier_connexion(args: dict) -> dict:
    """Return the Courrier Graph connection, scope, readiness, and probe status."""
    raw = dict(graph_courrier.verifier_connexion())
    expiration_utc = raw.pop("expiration_utc", None)
    raw["expiration"] = iso_mtl(_as_utc(expiration_utc))

    mirror_active = bool(Config.MIROIR_ONEDRIVE_ACTIF)
    motifs: list[str] = []
    if not raw.get("configure"):
        motifs.append("Module Courrier non configuré.")
    if not raw.get("interrupteur_actif"):
        motifs.append("Interrupteur COURRIER_ACTIF désactivé.")
    if raw.get("configure"):
        if raw.get("reconsentement_requis"):
            motifs.append("Reconsentement ou rotation de secret Microsoft requis.")
        elif not raw.get("jeton_valide"):
            motifs.append("Jeton Microsoft Graph invalide ou absent.")
        if raw.get("jeton_valide"):
            if not raw.get("envoi_absent"):
                motifs.append(
                    "Permission interdite Mail.Send présente sur le jeton."
                )
            else:
                if not raw.get("boite_accessible"):
                    motifs.append("Boîte de réception Outlook inaccessible.")
                if mirror_active and not raw.get("onedrive_accessible"):
                    motifs.append("Bibliothèque SharePoint miroir inaccessible.")
    if raw.get("erreur") and not motifs:
        motifs.append(str(raw["erreur"]))

    raw["motifs"] = motifs
    raw["pret"] = bool(not motifs and raw.get("erreur") is None)

    healthy = bool(
        raw.get("jeton_valide")
        and raw.get("boite_accessible")
        and raw.get("envoi_absent")
        and (not mirror_active or raw.get("onedrive_accessible"))
    )
    log_courrier_event(
        "courrier_connexion",
        "success" if healthy else "failure",
        configure=bool(raw.get("configure")),
        jeton_valide=bool(raw.get("jeton_valide")),
        boite_accessible=bool(raw.get("boite_accessible")),
        onedrive_accessible=bool(raw.get("onedrive_accessible")),
        envoi_absent=bool(raw.get("envoi_absent")),
    )
    return raw


# ── list_courriels (read) ───────────────────────────────────────────────


def list_courriels(args: dict) -> dict:
    """Inventory Outlook Inbox or SentItems oldest-first with bounded previews."""
    if not Config.courrier_configured():
        raise ToolArgumentError("Le module Courrier n'est pas configuré.")
    premier = int(args.get("premier", 0))
    nombre = int(args.get("nombre", courrier_service.DEFAULT_NOMBRE))
    provenance = str(args.get("provenance") or "recus").strip()
    filtre = str(args.get("filtre") or "tous").strip()
    depuis = args.get("depuis")
    try:
        return courrier_service.inventorier_courriels(
            premier=premier,
            nombre=nombre,
            provenance=provenance,
            filtre=filtre,
            depuis=depuis,
        )
    except ValueError as exc:
        raise ToolArgumentError(str(exc)) from exc
    except graph_courrier.CourrierGraphError as exc:
        log_courrier_event(
            "courrier_inventaire",
            "failure",
            reason="graph_error",
            status_code=exc.status_code,
        )
        raise ToolArgumentError(graph_courrier.format_graph_error_fr(exc))
    except Exception:
        log_unexpected("mcp list_courriels failed")
        raise ToolArgumentError(
            "L'inventaire des courriels a échoué — réessayez dans un instant."
        )


# ── save_courriels (WRITE) ──────────────────────────────────────────────


def _persist_save_courriels(payload: dict) -> dict:
    """Strip PII filenames/paths before saving payload to ``mcp_idempotency``."""
    out = dict(payload)
    msgs = out.get("messages")
    if isinstance(msgs, list):
        cleaned_msgs = []
        for msg in msgs:
            if not isinstance(msg, dict):
                cleaned_msgs.append(msg)
                continue
            m_copy = dict(msg)
            fichiers = m_copy.get("fichiers")
            if isinstance(fichiers, list):
                m_copy["fichiers"] = [
                    {k: v for k, v in f.items() if k not in ("nom", "chemin")}
                    if isinstance(f, dict)
                    else f
                    for f in fichiers
                ]
            cleaned_msgs.append(m_copy)
        out["messages"] = cleaned_msgs
    return out


def _rehydrate_save_courriels(stored: dict) -> dict:
    return stored


register_persistence_hooks(
    "save_courriels",
    persist=_persist_save_courriels,
    rehydrate=_rehydrate_save_courriels,
)


def _save_courriels_impl(args: dict) -> dict:
    if not Config.COURRIER_ACTIF:
        log_courrier_event(
            "courrier_enregistrement",
            "refused",
            reason="switch_off",
        )
        raise ToolArgumentError(
            "Le module Courrier est désactivé (COURRIER_ACTIF=false)."
        )
    if not Config.courrier_configured():
        raise ToolArgumentError("Le module Courrier n'est pas configuré.")
    try:
        uid = storage_identity.owner_uid()
    except storage_identity.StorageIdentityUnavailable as exc:
        raise ToolArgumentError(
            storage_identity.public_message(exc)
        ) from exc
    messages = list(args.get("messages") or [])
    try:
        payload = courrier_service.enregistrer_courriels(
            messages,
            user_id=uid,
        )
    except graph_courrier.CourrierNotConfigured as exc:
        raise ToolArgumentError(
            "Le module Courrier n'est pas configuré."
        ) from exc
    except graph_courrier.CourrierGraphError as exc:
        raise ToolArgumentError(
            graph_courrier.format_graph_error_fr(exc)
        ) from exc
    except PermissionError as exc:
        raise ToolArgumentError(
            "Le module Courrier est désactivé (COURRIER_ACTIF=false)."
        ) from exc
    except ValueError as exc:
        raise ToolArgumentError(
            "Paramètres de sauvegarde Courrier invalides."
        ) from exc
    except Exception:
        log_unexpected("mcp save_courriels failed")
        raise
    if (
        payload.get("echecs", 0) > 0
        or payload.get("differes", 0) > 0
    ):
        payload[NO_REPLAY_KEY] = True
    return payload


def save_courriels(args: dict) -> dict:
    """Save approved Outlook emails & attachments into OneDrive, Athena, and registry."""
    return run_write("save_courriels", args, lambda: _save_courriels_impl(args))


# ── move_courriels (WRITE) ──────────────────────────────────────────────


def _move_courriels_impl(args: dict) -> dict:
    if not Config.COURRIER_ACTIF:
        log_courrier_event(
            "courrier_classement",
            "refused",
            reason="switch_off",
        )
        raise ToolArgumentError(
            "Le module Courrier est désactivé (COURRIER_ACTIF=false)."
        )
    if not Config.courrier_configured():
        raise ToolArgumentError("Le module Courrier n'est pas configuré.")
    messages = list(args.get("messages") or [])
    try:
        payload = courrier_service.deplacer_courriels(messages)
    except graph_courrier.CourrierNotConfigured as exc:
        raise ToolArgumentError(
            "Le module Courrier n'est pas configuré."
        ) from exc
    except graph_courrier.CourrierGraphError as exc:
        raise ToolArgumentError(
            graph_courrier.format_graph_error_fr(exc)
        ) from exc
    except PermissionError as exc:
        raise ToolArgumentError(
            "Le module Courrier est désactivé (COURRIER_ACTIF=false)."
        ) from exc
    except ValueError as exc:
        raise ToolArgumentError(
            "Paramètres de classement Courrier invalides."
        ) from exc
    except Exception:
        log_unexpected("mcp move_courriels failed")
        raise
    if (
        payload.get("echecs", 0) > 0
        or payload.get("differes", 0) > 0
    ):
        payload[NO_REPLAY_KEY] = True
    return payload


def move_courriels(args: dict) -> dict:
    """Move saved Outlook emails under Archive > Dossiers or tag them for triage."""
    return run_write("move_courriels", args, lambda: _move_courriels_impl(args))


# ── record_trust_entry (WRITE) ──────────────────────────────────────────

_TRUST_FEE_ARGS = ("invoice_id", "admin_account_id", "admin_date")
_TRUST_NO_DOSSIER_PURPOSES = ("intérêts", "frais_bancaires")
_TRUST_ISSUED = ("envoyée", "en_retard")
# The purposes whose NAME decides the direction (the lot's design, guard 7 of
# record_trust_entry). « Dépôt du client » paid OUT, or « Remise au client »
# paid IN, would print a false line in the register art. 38 requires — the
# money moving one way, its Objet column saying the other. The map and the
# RULE are the MODEL's since decision D24 (models/trust.PURPOSE_DIRECTIONS,
# refused as ``objet_sens_incohérent`` for every caller, the web form
# included); the handler REPEATS the refusal before the model so it names
# `purpose` and `direction`, and the integrity script lists the incoherent
# pairs already in the register as notes.
_TRUST_PURPOSE_DIRECTION = comptabilite_service.TRUST_PURPOSE_DIRECTIONS
_TRUST_DIRECTION_WORDS = {"recette": "une recette", "déboursé": "un déboursé"}
# A fee payment's administration-side floor refusals name the WEB form's
# field; the connector's caller knows it by another name.
_FEE_ADMIN_DATE_REASONS = (
    "date_administration_verrouillée", "date_administration_verrouillée_jour",
)


def record_trust_entry(args: dict) -> dict:
    return run_write("record_trust_entry", args,
                     lambda: _record_trust_entry_impl(args))


def _record_trust_entry_impl(args: dict) -> dict:
    purpose = args.get("purpose") or ""
    direction = args.get("direction") or ""
    method = args.get("method") or ""
    fee = purpose == "virement_honoraires"
    tx_date = _write_date(args, "date", required=True)
    _not_future(tx_date, "date")
    if not fee:
        stray = [k for k in _TRUST_FEE_ARGS if k in args]
        if stray:
            raise ToolArgumentError(
                ", ".join(f"`{k}`" for k in stray) + " ne vaut que pour un "
                "paiement d'honoraires (purpose « virement_honoraires »).")
    implied = _TRUST_PURPOSE_DIRECTION.get(purpose)
    if implied and direction != implied:
        label = comptabilite_service.TRUST_PURPOSE_LABELS.get(purpose, purpose)
        raise ToolArgumentError(
            f"L'objet « {label} » est {_TRUST_DIRECTION_WORDS[implied]} "
            f"(`direction` « {implied} ») : inscrit en "
            f"{direction or 'sens inconnu'}, il ferait dire au registre le "
            "contraire du mouvement. Rien n'a été inscrit.",
            reason="accounting_refused")
    if direction == "déboursé" and method == "comptant":
        raise ToolArgumentError(
            "Aucun retrait en espèces du compte général en fidéicommis "
            "(art. 57, RLRQ c. B-1, r. 5). Le remboursement en espèces de "
            "l'art. 72 s'inscrit dans l'application, qui exige la recette en "
            "espèces qu'il rembourse.", reason="accounting_refused")
    if fee:
        if direction != "déboursé":
            raise ToolArgumentError(
                "Un paiement d'honoraires est un déboursé (`direction` "
                "« déboursé »).")
        if method not in ("chèque", "virement"):
            raise ToolArgumentError(
                "Un paiement d'honoraires ne se retire du fidéicommis que par "
                "chèque à l'ordre de l'avocat ou par virement à un compte qui "
                "n'est pas en fidéicommis (art. 58) : `method` « chèque » ou "
                "« virement ».", reason="accounting_refused")
        for key, what in (("invoice_id", "la facture de Pallas Athéna qu'il "
                                         "acquitte (list_invoices)"),
                          ("admin_account_id", "le compte d'opérations où les "
                                               "honoraires sont déposés "
                                               "(get_admin_ledger)")):
            if not (args.get(key) or "").strip():
                raise ToolArgumentError(
                    f"Un paiement d'honoraires exige `{key}` : {what}.")

    dossier_id = (args.get("dossier_id") or "").strip()
    client_id = (args.get("client_id") or "").strip()
    if bool(dossier_id) != bool(client_id):
        raise ToolArgumentError(
            "`dossier_id` et `client_id` vont ensemble : le client dont les "
            "fonds bougent, dans son dossier — ou aucun des deux.")
    if not dossier_id and purpose not in _TRUST_NO_DOSSIER_PURPOSES:
        raise ToolArgumentError(
            "Sans dossier ni client, seuls les intérêts et les frais "
            "bancaires s'inscrivent : nommez `dossier_id` et `client_id`.")
    if not dossier_id and direction == "déboursé":
        # The model's own verdict, said for what it is: a déboursé draws
        # only on a CLIENT's cleared funds (art. 59), and with no client the
        # cleared balance it checks is 0 — every such déboursé is refused,
        # always, under « solde compensé insuffisant … attendez la
        # compensation », a wait that never ends.
        raise ToolArgumentError(
            "Un déboursé sans dossier ni client n'est jamais permis : le "
            "registre ne laisse sortir que les fonds compensés d'un client, "
            "et aucun client n'en porte ici — attendre une compensation n'y "
            "changera rien. Rien n'a été inscrit.",
            reason="accounting_refused")
    if dossier_id:
        dossier = _read_dossier_strict(dossier_id)
        if client_id not in (dossier.get("client_ids") or []):
            raise ToolArgumentError(
                "`client_id` n'est pas un client de ce dossier (get_dossier "
                "liste ses clients).")

    counterparty = _register_text(args, "counterparty", COUNTERPARTY_MAX_CHARS)
    warnings: list[str] = []
    if fee:
        # D23 (art. 58): the lawyer or his firm, nobody else — the model's
        # rule, repeated to name the argument.
        counterparty, payee_warning = _fee_payee(counterparty, method)
        if payee_warning:
            warnings.append(payee_warning)
    elif not counterparty:
        raise ToolArgumentError(
            "`counterparty` est requis : qui a versé la somme, ou qui la "
            "reçoit (« Somme reçue de / Bénéficiaire »).")
    data: dict[str, Any] = {
        "account_id": (args.get("account_id") or "").strip(),
        "direction": direction,
        "purpose": purpose,
        "method": method,
        "amount": int(args["amount_cents"]),
        "date": tx_date,
        "counterparty": counterparty,
        "dossier_id": dossier_id or None,
        "client_id": client_id or None,
        "reference": _register_text(args, "reference", REGISTER_REFERENCE_MAX_CHARS),
        "description": _register_text(
            args, "description", REGISTER_DESCRIPTION_MAX_CHARS),
    }

    if fee:
        invoice_id = args["invoice_id"].strip()
        admin_date = _write_date(args, "admin_date", required=False)
        if admin_date is not None:
            _not_future(admin_date, "admin_date")
            if admin_date.date() < tx_date.date():
                raise ToolArgumentError(
                    "`admin_date` précède `date` : les honoraires n'arrivent "
                    "pas au compte d'opérations avant d'avoir quitté le "
                    "fidéicommis.")
        try:
            invoice = comptabilite_service.resolve_fee_invoice(
                dossier_id=dossier_id, invoice_id=invoice_id)
        except comptabilite_service.ComptabiliteRefus as refusal:
            raise ToolArgumentError(refusal.message, reason="accounting_refused")
        # The model's guards, repeated before it in ITS order, each in the
        # model's own words where they are the model's (D20, D21).
        if invoice_model.standing_write_offs(invoice):
            # Lot 3a: a standing radiation settles the invoice — judged
            # before its status, which the radiation leaves « payée ». Only
            # the lawyer cancels it, in the application.
            raise ToolArgumentError(
                comptabilite_service.message_refus_fideicommis("facture_radiee")
                + " Rien n'a été inscrit.", reason="accounting_refused")
        if invoice.get("status") not in _TRUST_ISSUED:
            # D20 (art. 56 2°): the sending is the lawyer's to attest — the
            # refusal says the rule and who attests, never a way around it.
            raise ToolArgumentError(
                comptabilite_service.message_refus_fideicommis("facture_non_émise")
                + " Rien n'a été inscrit.", reason="accounting_refused")
        client_refusal = trust_model.fee_invoice_client_refusal(
            invoice, dossier, client_id)
        if client_refusal:
            # D21: one client's trust funds never settle another client's
            # invoice — and an invoice that names none, in a dossier of
            # several, settles from nobody's (whose funds is unknowable).
            # No override; the model's own predicate, so the two cannot
            # disagree. Names neither client nor amount.
            raise ToolArgumentError(
                comptabilite_service.message_refus_fideicommis(client_refusal)
                + " Rien n'a été inscrit.", reason="accounting_refused")
        if int(invoice.get("retainer_applied") or 0) > 0:
            raise ToolArgumentError(
                "Cette facture impute une provision : son solde dû en est "
                "déjà net, et un paiement d'honoraires tiré du fidéicommis la "
                "compterait deux fois. Refaites la facture sans provision.",
                reason="accounting_refused")
        if data["amount"] > invoice_model.balance_of(invoice):
            raise ToolArgumentError(
                "Le montant dépasse le solde dû de la facture ("
                f"{format_cents(invoice_model.balance_of(invoice))}).",
                reason="accounting_refused")
        data["invoice_id"] = invoice_id
        report = comptabilite_service.enregistrer_paiement_honoraires(
            data, admin_account_id=args["admin_account_id"].strip(),
            admin_date=admin_date, allow_external_ref=False,
        )
        if not report["ok"]:
            if report.get("reason") in _FEE_ADMIN_DATE_REASONS:
                report = {**report, "errors": list(report.get("errors") or []) + [
                    "Pour le connecteur, cette date du dépôt est l'argument "
                    "`admin_date` (par défaut, la date du retrait)."]}
            _raise_register_refusal(report)
        entry = report["trust_entry"]
    else:
        report = comptabilite_service.enregistrer_ecriture_fideicommis(data)
        if not report["ok"]:
            _raise_register_refusal(report)
        entry = report["entry"]

    # ── Committed: nothing below may refuse. ───────────────────────────
    warnings += list(report.get("warnings") or [])
    if direction == "recette":
        warnings.append(
            "La recette est EN CIRCULATION : ses fonds ne serviront à un "
            "déboursé qu'une fois compensée, à la date du relevé bancaire "
            "(clear_register_entries).")
    invoice_block = _invoice_block(report.get("invoice"))
    if fee and invoice_block:
        warnings.append(
            f"Paiement inscrit sur la facture {invoice_block['invoice_number']} "
            f"(maintenant « {invoice_block['status_after']} », solde "
            f"{invoice_block['balance_display']}). Rien n'a été envoyé au "
            "client.")
    admin_recette = report.get("admin_recette") if fee else None
    return {
        "recorded": True,
        "entity_type": "trust_fee_payment" if fee else "trust_transaction",
        "entity": _trust_register_row(entry),
        "client_balance": _client_balance(report.get("client_balance")),
        "admin_recette": (_admin_register_row(admin_recette)
                          if admin_recette else None),
        "invoice": invoice_block,
        "warnings": warnings,
    }


# ── record_admin_entry (WRITE) ──────────────────────────────────────────

_ADMIN_COMMON_ARGS = {"account_id", "kind", "amount_cents", "date", "method",
                      "idempotency_key"}
# The arguments each kind takes beyond the common ones — any other is
# REFUSED, never ignored (_refuse_foreign_args) — and the one source of what
# _record_admin_entry_impl reads: each optional link is read only when its
# kind's set holds it. A dépense and the refund of one
# (admin_ledger.CATEGORY_KINDS) take a category and a ventilation. The
# natures outside the firm's results (admin_ledger.NON_RESULT_KINDS: the
# lawyer's prélèvement and apport, a virement interne either way, a TPS/TVQ
# remittance or refund, a client's advance received here) take no
# category, ventilation, invoice nor supplier invoice — the model writes
# their split itself (admin_ledger.canonical_ventilation) — and only a
# virement interne or an advance may name a dossier: the lawyer's own money
# and the firm's TPS/TVQ never do (admin_ledger._nature_refusal, refused
# here naming the argument). Only a virement interne sortant carries a
# `transfer_purpose` (admin_ledger.TRANSFER_PURPOSES).
_ADMIN_KIND_ARGS = {
    "dépense": {"category", "ventilation", "net_cents", "gst_cents",
                "qst_cents", "dossier_id", "supplier_invoice_ref",
                "counterparty", "reference", "description",
                "already_cleared_date"},
    "remboursement_depense": {"category", "ventilation", "net_cents",
                              "gst_cents", "qst_cents", "dossier_id",
                              "supplier_invoice_ref", "counterparty",
                              "reference", "description",
                              "already_cleared_date"},
    "recette_autre": {"dossier_id", "supplier_invoice_ref", "counterparty",
                      "reference", "description", "already_cleared_date"},
    "encaissement_facture": {"invoice_id", "counterparty", "reference",
                             "description", "already_cleared_date"},
    "prélèvement": {"counterparty", "reference", "description",
                    "already_cleared_date"},
    "apport": {"counterparty", "reference", "description",
               "already_cleared_date"},
    "virement_interne_sortant": {"dossier_id", "counterparty", "reference",
                                 "description", "already_cleared_date",
                                 "transfer_purpose"},
    "virement_interne_entrant": {"dossier_id", "counterparty", "reference",
                                 "description", "already_cleared_date"},
    "avance_honoraires": {"dossier_id", "counterparty", "reference",
                          "description", "already_cleared_date"},
    "remise_tps_tvq": {"counterparty", "reference", "description",
                       "already_cleared_date"},
    "remboursement_tps_tvq": {"counterparty", "reference", "description",
                              "already_cleared_date"},
    "paiement_carte": {"card_account_id", "reference", "description"},
}
_KIND_WHAT = {
    "dépense": "une dépense",
    "remboursement_depense": "un remboursement de dépense",
    "recette_autre": "une autre recette",
    "encaissement_facture": "un encaissement de facture",
    "prélèvement": "un prélèvement de l'avocat",
    "apport": "un apport de l'avocat",
    "virement_interne_sortant": "un virement interne",
    "virement_interne_entrant": "un virement interne",
    "avance_honoraires": "une avance d'honoraires",
    "remise_tps_tvq": "une remise de TPS/TVQ",
    "remboursement_tps_tvq": "un remboursement de TPS/TVQ",
    "paiement_carte": "un paiement de carte",
}
# The demonstrative of each kind that carries a category
# (admin_ledger.CATEGORY_KINDS) — « Le montant de cette dépense change ».
_KIND_THIS = {
    "dépense": "cette dépense",
    "remboursement_depense": "ce remboursement de dépense",
}


def _ventilation_split(args: dict, amount: int, kind: str = "dépense") -> dict:
    """The TPS/TVQ split of a dépense or of its refund (*kind*) from its
    declared mode — the model's own fields. The register never guesses: no
    mode, no split."""
    mode = args.get("ventilation")
    triple = [k for k in ("net_cents", "gst_cents", "qst_cents") if k in args]
    if mode != "détaillée" and triple:
        raise ToolArgumentError(
            ", ".join(f"`{k}`" for k in triple) + " ne vont qu'avec "
            "`ventilation` « détaillée ».")
    if mode == "ventiler":
        net, tps, tvq = comptabilite_service.ventiler_montant(amount)
    elif mode == "sans_taxe":
        net, tps, tvq = amount, 0, 0
    elif mode == "détaillée":
        missing = [k for k in ("net_cents", "gst_cents", "qst_cents")
                   if k not in args]
        if missing:
            raise ToolArgumentError(
                "`ventilation` « détaillée » exige net_cents, gst_cents et "
                "qst_cents.")
        net, tps, tvq = (int(args["net_cents"]), int(args["gst_cents"]),
                         int(args["qst_cents"]))
        if net + tps + tvq != amount:
            raise ToolArgumentError(
                f"net_cents + gst_cents + qst_cents ({net + tps + tvq}) "
                f"doivent égaler le montant ({amount}).")
    else:
        what = _KIND_WHAT.get(kind, kind)
        raise ToolArgumentError(
            f"{what[:1].upper()}{what[1:]} exige `ventilation` : « ventiler » "
            "(extraire la TPS et la TVQ du montant taxes incluses), "
            "« sans_taxe » (aucun crédit de taxe réclamé) ou « détaillée » "
            "(net_cents, gst_cents, qst_cents).")
    return {"net_amount": net, "gst_amount": tps, "qst_amount": tvq}


def _read_invoice_strict(invoice_id: str) -> dict:
    try:
        invoice = comptabilite_service.lire_facture(invoice_id)
    except Exception:
        log_unexpected("mcp accounting: invoice unreadable")
        raise ToolArgumentError(_ACCOUNTING_UNREADABLE,
                                reason="accounting_refused")
    if invoice is None:
        raise ToolArgumentError(
            f"Facture introuvable : {invoice_id} (list_invoices).")
    return invoice


def record_admin_entry(args: dict) -> dict:
    return run_write("record_admin_entry", args,
                     lambda: _record_admin_entry_impl(args))


def _record_admin_entry_impl(args: dict) -> dict:
    kind = args.get("kind") or ""
    allowed = _ADMIN_KIND_ARGS[kind]
    _refuse_foreign_args(args, _ADMIN_COMMON_ARGS | allowed, _KIND_WHAT[kind])
    amount = int(args["amount_cents"])
    day = _write_date(args, "date", required=True)
    _not_future(day, "date")
    method = args.get("method") or ""
    account_id = (args.get("account_id") or "").strip()
    reference = _register_text(args, "reference", REGISTER_REFERENCE_MAX_CHARS)
    description = _register_text(args, "description",
                                 REGISTER_DESCRIPTION_MAX_CHARS)
    warnings: list[str] = []

    if kind == "paiement_carte":
        card_id = (args.get("card_account_id") or "").strip()
        if not card_id:
            raise ToolArgumentError(
                "Un paiement de carte exige `card_account_id` : la carte "
                "payée (get_admin_ledger).")
        report = comptabilite_service.enregistrer_paiement_carte(
            account_id, card_id, amount, day, method,
            reference=reference, description=description,
        )
        if not report["ok"]:
            _raise_register_refusal(report)
        return {
            "recorded": True,
            "entity_type": "admin_card_payment",
            "entity": _admin_register_row(report["entry"]),
            "card_leg": (_admin_register_row(report["card_leg"])
                         if report.get("card_leg") else None),
            "invoice": None,
            "warnings": [
                "Deux écritures liées sont inscrites et déjà compensées à "
                "leur date : le déboursé au compte d'opérations et la recette "
                "à la carte.",
            ],
        }

    counterparty = _register_text(args, "counterparty", COUNTERPARTY_MAX_CHARS)
    if not counterparty:
        raise ToolArgumentError(
            "`counterparty` est requis : le payeur ou le fournisseur, comme "
            "le document bancaire le nomme — pour un virement interne, "
            "l'autre compte (« Compte en fidéicommis », un compte "
            "d'épargne) ; pour une remise ou un remboursement de TPS/TVQ, "
            "l'administration fiscale ; pour une avance d'honoraires, le "
            "client.")
    cleared = _write_date(args, "already_cleared_date", required=False)
    if cleared is not None:
        _not_future(cleared, "already_cleared_date")
        if cleared.date() < day.date():
            raise ToolArgumentError(
                "`already_cleared_date` précède `date` : une compensation ne "
                "précède jamais l'opération.")
    data: dict[str, Any] = {
        "account_id": account_id,
        "kind": kind,
        "amount": amount,
        "date": day,
        "method": method,
        "counterparty": counterparty,
        "reference": reference,
        "description": description,
    }
    # Each optional link under its OWN membership test: the kind's argument
    # set is the one source of what it may carry (a virement interne names
    # a dossier but no supplier invoice; the lawyer's own money, neither).
    if "supplier_invoice_ref" in allowed:
        data["supplier_invoice_ref"] = _register_text(
            args, "supplier_invoice_ref", REGISTER_REFERENCE_MAX_CHARS)
    if "dossier_id" in allowed:
        dossier_id = (args.get("dossier_id") or "").strip()
        if dossier_id:
            _read_dossier_strict(dossier_id)
            data["dossier_id"] = dossier_id
    if "transfer_purpose" in allowed and args.get("transfer_purpose"):
        data["transfer_purpose"] = args["transfer_purpose"]
    if kind in comptabilite_service.ADMIN_CATEGORY_KINDS:
        if not args.get("category"):
            raise ToolArgumentError(
                f"{_KIND_WHAT[kind][:1].upper()}{_KIND_WHAT[kind][1:]} exige "
                "`category` (get_reference_vocabulary ne la liste pas : voyez "
                "l'énumération du schéma).")
        data["category"] = args["category"]
        data.update(_ventilation_split(args, amount, kind))
    if kind == "encaissement_facture":
        invoice_id = (args.get("invoice_id") or "").strip()
        if not invoice_id:
            raise ToolArgumentError(
                "Un encaissement de facture exige `invoice_id` : la facture "
                "payée (list_invoices).")
        invoice = _read_invoice_strict(invoice_id)
        if invoice_model.standing_write_offs(invoice):
            # Lot 3a — the model's guard, in its order and its words: a
            # standing radiation settles the invoice (it reads « payée »),
            # and only the lawyer cancels it, in the application.
            raise ToolArgumentError(
                comptabilite_service.message_refus_administration(
                    "facture_radiee"), reason="accounting_refused")
        if invoice.get("status") not in _TRUST_ISSUED:
            raise ToolArgumentError(
                "La facture doit être envoyée (ou en retard) pour être "
                "encaissée.", reason="accounting_refused")
        if amount > invoice_model.balance_of(invoice):
            raise ToolArgumentError(
                "Le montant dépasse le solde dû de la facture ("
                f"{format_cents(invoice_model.balance_of(invoice))}) : un "
                "trop-perçu s'encaisse au compte en fidéicommis.",
                reason="accounting_refused")
        if int(invoice.get("retainer_applied") or 0) > 0:
            warnings.append(
                "Cette facture impute une provision : son solde dû en est "
                "déjà net. N'encaissez ici que ce que le client a versé EN "
                "PLUS de la provision.")
        data["invoice_id"] = invoice_id

    report = comptabilite_service.enregistrer_ecriture_administration(
        data, cleared_date=cleared)
    if not report["ok"]:
        _raise_register_refusal(report)

    # ── Committed: nothing below may refuse. ───────────────────────────
    invoice_block = _invoice_block(report.get("invoice"))
    if invoice_block:
        warnings.append(
            f"Paiement inscrit sur la facture {invoice_block['invoice_number']} "
            f"(maintenant « {invoice_block['status_after']} », solde "
            f"{invoice_block['balance_display']}).")
    if cleared is None:
        warnings.append(
            "L'écriture est EN CIRCULATION jusqu'à sa compensation, à la date "
            "du relevé (clear_register_entries).")
    return {
        "recorded": True,
        "entity_type": "admin_transaction",
        "entity": _admin_register_row(report["entry"]),
        "card_leg": None,
        "invoice": invoice_block,
        "warnings": warnings + list(report.get("warnings") or []),
    }


# ── update_admin_entry (WRITE, edit) ────────────────────────────────────

_ADMIN_EDIT_KEYS = ("date", "kind", "amount_cents", "method", "category",
                    "ventilation", "net_cents", "gst_cents", "qst_cents",
                    "dossier_id", "supplier_invoice_ref", "counterparty",
                    "reference", "description", "transfer_purpose")


def _kind_move_refusal(before: str, after: str) -> str:
    """The refusal of an edit moving an entry from kind *before* to *after*
    across signs — the model's ``changement_de_sens``, said with the kinds
    the entry MAY become (the service's copy of the model's table, so the
    two never disagree) and the connector's way out."""
    labels = comptabilite_service.ADMIN_KIND_LABELS
    options = [f"`{k}` (« {labels.get(k, k)} »)"
               for k in comptabilite_service.ADMIN_KIND_MOVES.get(before, ())]
    listed = (", ".join(options[:-1]) + " ou " + options[-1]
              if len(options) > 1 else "".join(options))
    return (
        f"`kind` : une écriture « {labels.get(before, before)} » ne peut pas "
        f"devenir « {labels.get(after, after)} » — ce passage inverserait le "
        f"sens de l'opération. Elle peut devenir {listed}. Sinon, "
        "contre-passez-la (reverse_register_entry, register « admin »), "
        "puis inscrivez la bonne écriture (record_admin_entry). Rien n'a été "
        "écrit.")


def update_admin_entry(args: dict) -> dict:
    return run_write("update_admin_entry", args,
                     lambda: _update_admin_entry_impl(args))


def _update_admin_entry_impl(args: dict) -> dict:
    tx_id = str(args.get("tx_id") or "").strip()
    existing = _read_register_entry("admin", tx_id)
    wanted = str(args.get("expected_etag") or "")
    if "expected_etag" not in args:
        raise ToolArgumentError(
            "`expected_etag` est requis : l'etag de l'écriture lue par "
            "get_admin_ledger. Rien n'a été écrit.")
    if wanted != concurrency.etag_of(existing):
        raise _stale_refusal("update_admin_entry", _ADMIN_SUBJECT, existing)
    if not any(k in args for k in _ADMIN_EDIT_KEYS):
        raise ToolArgumentError(
            "Aucune modification demandée : nommez au moins un champ à "
            "corriger.")
    floor = _lock_floor("admin", existing.get("account_id") or "")
    lock = comptabilite_service.motif_verrou_administration(existing, floor)
    if lock:
        raise ToolArgumentError(
            "Cette écriture n'est plus modifiable : "
            + _ADMIN_LOCK_ADVICE.get(lock, "elle est verrouillée")
            + ". Corrigez-la par reverse_register_entry (register « admin »), "
            "puis inscrivez l'écriture voulue.", reason="accounting_refused")

    data: dict[str, Any] = {}
    if "date" in args:
        day = _write_date(args, "date", required=True)
        _not_future(day, "date")
        data["date"] = day
    if "kind" in args:
        data["kind"] = args["kind"]
    if "amount_cents" in args:
        data["amount"] = int(args["amount_cents"])
    if "method" in args:
        data["method"] = args["method"]
    if "counterparty" in args:
        value = _register_text(args, "counterparty", COUNTERPARTY_MAX_CHARS)
        if not value:
            raise ToolArgumentError("`counterparty` ne peut pas être vide.")
        data["counterparty"] = value
    for key, limit in (("reference", REGISTER_REFERENCE_MAX_CHARS),
                       ("supplier_invoice_ref", REGISTER_REFERENCE_MAX_CHARS),
                       ("description", REGISTER_DESCRIPTION_MAX_CHARS)):
        if key in args:
            data[key] = _register_text(args, key, limit)
    if "dossier_id" in args:
        data["dossier_id"] = str(args.get("dossier_id") or "").strip() or None

    kind_before = existing.get("kind") or ""
    kind_after = data.get("kind", kind_before)
    # The model's passages between kinds (admin_ledger.KIND_MOVES, through
    # the service), repeated before it so the refusal names `kind` and the
    # connector's own way out — a reversal, then the right entry (the
    # model's text offers a deletion the connector never makes). Judged only
    # for a kind the table governs: any other kind is locked above.
    if (kind_before in comptabilite_service.ADMIN_KIND_MOVES
            and not comptabilite_service.passage_de_nature_permis(
                kind_before, kind_after)):
        raise ToolArgumentError(_kind_move_refusal(kind_before, kind_after),
                                reason="accounting_refused")
    # The lawyer's own money and the firm's TPS/TVQ never carry a dossier
    # (admin_ledger.NO_DOSSIER_KINDS; the model refuses it too) — judged on
    # the entry as it WILL be: the dossier the call sends, or the one the
    # entry keeps. Before the dossier's read: its existence is not the
    # question.
    if (kind_after in comptabilite_service.ADMIN_NO_DOSSIER_KINDS
            and data.get("dossier_id", existing.get("dossier_id"))):
        what = _KIND_WHAT.get(kind_after, kind_after)
        raise ToolArgumentError(
            f"{what[:1].upper()}{what[1:]} ne se rattache à aucun dossier : "
            "envoyez `dossier_id` vide (\"\"), qui retire le lien. Rien n'a "
            "été écrit.", reason="accounting_refused")
    if data.get("dossier_id"):
        _read_dossier_strict(data["dossier_id"])
    # Only a virement interne sortant carries a purpose
    # (admin_ledger.TRANSFER_PURPOSES; the model refuses it too) — judged on
    # the kind the entry WILL be, naming the argument.
    if "transfer_purpose" in args:
        purpose = str(args.get("transfer_purpose") or "")
        if purpose and kind_after != "virement_interne_sortant":
            raise ToolArgumentError(
                "`transfer_purpose` ne vaut que pour un virement interne "
                "sortant (« avances » : les avances de clients reçues ici, "
                "versées au fidéicommis). Rien n'a été écrit.",
                reason="accounting_refused")
        data["transfer_purpose"] = purpose

    amount_after = data.get("amount", int(existing.get("amount") or 0))
    if kind_after in comptabilite_service.ADMIN_CATEGORY_KINDS:
        what = _KIND_WHAT.get(kind_after, kind_after)
        category = args.get("category") or existing.get("category")
        if not category:
            raise ToolArgumentError(
                f"{what[:1].upper()}{what[1:]} exige `category`.")
        if "category" in args:
            data["category"] = args["category"]
        becomes = existing.get("kind") != kind_after
        amount_moves = "amount" in data and data["amount"] != existing.get("amount")
        if "ventilation" in args or any(
                k in args for k in ("net_cents", "gst_cents", "qst_cents")):
            data.update(_ventilation_split(args, amount_after, kind_after))
        elif becomes or amount_moves:
            lead = (f"Le montant de {_KIND_THIS[kind_after]} change"
                    if amount_moves else f"Cette écriture devient {what}")
            raise ToolArgumentError(
                lead + " : fournissez sa `ventilation` — « ventiler », "
                "« sans_taxe » ou « détaillée » (net_cents, gst_cents, "
                "qst_cents). La ventilation enregistrée ne vaut que pour "
                "l'écriture telle qu'elle était ; le registre ne devine "
                "jamais laquelle de ses parts absorbe la correction.")
    else:
        stray = [k for k in ("category", "ventilation", "net_cents",
                             "gst_cents", "qst_cents") if k in args]
        if stray:
            # The kinds it names are the model's editable ones but those
            # that carry a category (KIND_MOVES' keys, through the
            # service): a nature joining them names itself (final review
            # of lot A — the list was restated by hand and went stale
            # twice).
            others = list(dict.fromkeys(
                _KIND_WHAT.get(k, k)
                for k in comptabilite_service.ADMIN_KIND_MOVES
                if k not in comptabilite_service.ADMIN_CATEGORY_KINDS))
            listed = ", ".join(others[:-1]) + " et " + others[-1]
            raise ToolArgumentError(
                ", ".join(f"`{k}`" for k in stray) + " ne vaut que pour une "
                "dépense ou un remboursement de dépense : "
                f"{listed} ne portent ni catégorie ni ventilation.")

    report = comptabilite_service.modifier_ecriture_administration(
        tx_id, data, expected_etag=wanted)
    if not report["ok"]:
        if report.get("stale"):
            try:
                current = comptabilite_service.lire_ecriture("admin", tx_id)
            except Exception:
                current = None
            lock = None
            if current is not None:
                try:
                    lock = comptabilite_service.motif_verrou_administration(
                        current, comptabilite_service.plancher_conciliation(
                            "admin", current.get("account_id") or ""))
                except Exception:
                    lock = None
            if lock:
                # Changed since the read AND no longer editable — typically
                # cleared meanwhile (the web « Compenser », a parallel call).
                # « Redo it with its current etag » would send the caller
                # into the lock refusal next; the way out is the reversal
                # (the web edit route's redirect, for the same case).
                raise ToolArgumentError(
                    "Cette écriture d'administration a changé depuis votre "
                    "lecture et n'est plus modifiable : "
                    + _ADMIN_LOCK_ADVICE.get(lock, "elle est verrouillée")
                    + ". Rien n'a été écrit. Corrigez-la par "
                    "reverse_register_entry (register « admin »).",
                    reason="stale_etag")
            raise _stale_refusal("update_admin_entry", _ADMIN_SUBJECT, current)
        _raise_register_refusal(report)

    # ── Committed (or a no-op): nothing below may refuse. ──────────────
    changed = list(report.get("changed_fields") or [])
    warnings = [] if changed else [
        "Toutes les valeurs nommées étaient déjà enregistrées : rien n'a été "
        "écrit."]
    return {
        "updated": True,
        "outcome": "applied" if changed else "unchanged",
        "changed_fields": changed,
        "entity": _admin_register_row(report["entry"]),
        "warnings": warnings,
    }


# ── clear_register_entries (WRITE, status) ──────────────────────────────


def _clear_stale_refusal(stale_ids: list) -> ToolArgumentError:
    """An administration entry changed since the caller's read — the batch
    is refused whole, each such entry named (ids only, never an amount or a
    description). The remedy is a re-read against the STATEMENT, not a
    blind retry with fresher etags: the amount that changed is the very
    thing the call was about to certify."""
    return ToolArgumentError(
        "Écriture(s) d'administration modifiée(s) depuis votre lecture : "
        + ", ".join(stale_ids) + ". Rien n'a été compensé. Relisez le "
        "registre (get_admin_ledger), vérifiez de nouveau chaque montant "
        "contre le relevé, puis renvoyez l'appel avec les etags actuels.",
        reason="stale_etag",
    )


def clear_register_entries(args: dict) -> dict:
    return run_write("clear_register_entries", args,
                     lambda: _clear_register_entries_impl(args))


def _clear_register_entries_impl(args: dict) -> dict:
    register = args.get("register") or ""
    ids = [str(i or "").strip() for i in (args.get("tx_ids") or [])]
    if not ids or len(ids) > REGISTER_CLEAR_MAX:
        raise ToolArgumentError(
            f"`tx_ids` : de 1 à {REGISTER_CLEAR_MAX} écritures par appel.")
    doubles = sorted({i for i in ids if ids.count(i) > 1})
    if doubles:
        raise ToolArgumentError(
            "Une écriture figure plus d'une fois dans `tx_ids` ("
            + ", ".join(doubles) + ") : rien n'a été compensé. Chaque écriture "
            "ne se compense qu'une fois.")
    # The versions the caller compared with the statement (finitions,
    # money-3). An administration entry stays editable — in the application
    # and by update_admin_entry — until it is cleared, and clearing locks
    # it « on the statement »: a page, or a get_admin_ledger read, showing
    # 114,98 $ must never clear the 200,00 $ written meanwhile. The web's
    # « Compenser » carries its etag since lot 5b; this is the connector's
    # half. A trust entry never changes (only its status, refused below
    # when it is no longer en circulation), so the argument is refused
    # there rather than accepted and ignored.
    etags = [str(e or "") for e in (args.get("expected_etags") or [])]
    if register == "trust" and "expected_etags" in args:
        raise ToolArgumentError(
            "`expected_etags` ne vaut qu'au registre d'administration : une "
            "écriture du fidéicommis ne se modifie jamais, seul son statut "
            "change. Rien n'a été compensé.")
    if register == "admin":
        if "expected_etags" not in args:
            raise ToolArgumentError(
                "`expected_etags` est requis au registre d'administration : "
                "l'etag de chaque écriture lue par get_admin_ledger, dans "
                "l'ordre de `tx_ids`. Rien n'a été compensé.")
        if len(etags) != len(ids):
            raise ToolArgumentError(
                f"`expected_etags` doit compter un etag par écriture de "
                f"`tx_ids` ({len(ids)}), dans le même ordre. Rien n'a été "
                "compensé.")
    cleared_date = _write_date(args, "cleared_date", required=True)
    _not_future(cleared_date, "cleared_date")

    entries = [_read_register_entry(register, i) for i in ids]
    if register == "admin":
        # Checked FIRST (plan rule 3): the useful answer to an outdated view
        # is « re-read », not the first domain guard it happens to trip.
        stale = [tx_id for tx_id, entry, wanted in zip(ids, entries, etags)
                 if concurrency.etag_of(entry) != wanted]
        if stale:
            raise _clear_stale_refusal(stale)
    accounts = {e.get("account_id") for e in entries}
    if len(accounts) > 1:
        raise ToolArgumentError(
            "Les écritures de `tx_ids` appartiennent à plusieurs comptes : "
            "une compensation porte sur UN compte (un relevé). Rien n'a été "
            "compensé.")
    account_id = entries[0].get("account_id") or ""
    problems = []
    for tx_id, entry in zip(ids, entries):
        entry_day = _as_utc(entry.get("date"))
        if entry.get("status") != "en_circulation":
            problems.append(f"{tx_id} — « {entry.get('status')} », plus en "
                            "circulation")
        elif entry_day is not None and cleared_date.date() < entry_day.date():
            problems.append(f"{tx_id} — datée du {date_str(entry_day)}, "
                            "après la date du relevé")
    if problems:
        raise ToolArgumentError(
            "Rien n'a été compensé — écriture(s) refusée(s) : "
            + " ; ".join(problems) + ".", reason="accounting_refused")
    floor = _lock_floor(register, account_id)
    if floor is not None and cleared_date.date() <= _as_utc(floor).date():
        raise ToolArgumentError(
            f"`cleared_date` tombe dans une période déjà conciliée "
            f"(conciliation au {date_str(_as_utc(floor))}) : utilisez la "
            "date réelle du relevé, postérieure. Rien n'a été compensé.",
            reason="accounting_refused")

    if register == "trust":
        report = comptabilite_service.compenser_fideicommis(ids, cleared_date)
    else:
        # The model re-checks each version inside its transaction: an edit
        # landing between the read above and the commit refuses too.
        report = comptabilite_service.compenser_administration(
            ids, cleared_date, expected_etags=dict(zip(ids, etags)))
    if not report["ok"]:
        if report.get("stale"):
            raise _clear_stale_refusal(list(report.get("failed") or ids))
        failed = report.get("failed") or []
        if failed:
            report = {**report, "errors": list(report.get("errors") or []) + [
                "Écriture(s) en cause : " + ", ".join(failed) + "."]}
        _raise_register_refusal(report)

    # ── Committed: nothing below may refuse. ───────────────────────────
    by_id = {e.get("id"): e for e in report.get("entries") or []}
    rows = []
    for tx_id in ids:
        e = by_id.get(tx_id) or {}
        row: dict[str, Any] = {
            "id": tx_id,
            "sequence": int(e.get("sequence") or 0),
            "date": date_str(_as_utc(e.get("date"))),
            "direction": e.get("direction", "") or "",
            "status": e.get("status", "") or "",
            "cleared_date": date_str(_as_utc(e.get("cleared_date"))),
            "dossier_id": e.get("dossier_id") or "",
            "client_id": e.get("client_id") or "",
        }
        _register_money(row, "amount", e.get("amount", 0))
        rows.append(row)
    released = []
    for fund in report.get("released_funds") or []:
        item: dict[str, Any] = {"dossier_id": fund.get("dossier_id") or "",
                                "client_id": fund.get("client_id") or ""}
        _register_money(item, "amount", fund.get("amount", 0))
        released.append(item)
    return {
        "cleared": True,
        "register": register,
        "account_id": account_id,
        "cleared_date": date_str(cleared_date),
        "count": len(rows),
        "entries": rows,
        "released_funds": released,
        "warnings": list(report.get("warnings") or []),
    }


# ── reverse_register_entry (WRITE, correction) ──────────────────────────


def reverse_register_entry(args: dict) -> dict:
    return run_write("reverse_register_entry", args,
                     lambda: _reverse_register_entry_impl(args))


def _reverse_register_entry_impl(args: dict) -> dict:
    register = args.get("register") or ""
    tx_id = str(args.get("tx_id") or "").strip()
    reason = _register_text(args, "reason", REVERSAL_REASON_MAX_CHARS)
    if not reason:
        raise ToolArgumentError(
            "`reason` est requis : le motif s'imprime au registre.")
    if register == "trust" and "reversal_date" in args:
        raise ToolArgumentError(
            "`reversal_date` ne vaut qu'au registre d'administration : une "
            "contre-passation au fidéicommis est toujours datée du jour.")
    original = _read_register_entry(register, tx_id)
    if original.get("reversed_by_id"):
        raise ToolArgumentError(
            "Cette écriture a déjà été contre-passée : rien n'a été écrit.",
            reason="accounting_refused")
    is_correction = bool(original.get("reverses_id")) or (
        original.get("purpose") == "correction"
        or original.get("kind") == "correction")
    if is_correction:
        raise ToolArgumentError(
            "Une écriture de correction ne se contre-passe pas : réinscrivez "
            "plutôt l'écriture voulue.", reason="accounting_refused")
    if register == "trust" and original.get("purpose") == "virement_inter_dossiers":
        # Its reversal moves one client's funds back to another client —
        # a transfer between dossiers, which the connector never makes
        # (the « register_transfer » promise): the lawyer reverses it in the
        # application, where the two legs go together.
        raise ToolArgumentError(
            "Un virement entre dossiers se contre-passe dans l'application : "
            "sa contre-passation déplace les fonds d'un client vers un autre, "
            "ce que le connecteur ne fait jamais. Rien n'a été écrit.",
            reason="accounting_refused")
    if register == "admin" and original.get("trust_transaction_id"):
        if original.get("kind") == "virement_interne_sortant":
            raise ToolArgumentError(
                "Ce virement d'avances provient d'une opération liée au "
                "fidéicommis : contre-passez l'écriture du fidéicommis "
                f"({original['trust_transaction_id']}, register « trust ») — "
                "les deux registres suivent dans la même opération.",
                reason="accounting_refused",
            )
        raise ToolArgumentError(
            "Cette recette provient d'un paiement d'honoraires du "
            "fidéicommis : contre-passez l'écriture du fidéicommis "
            f"({original['trust_transaction_id']}, register « trust ») — la "
            "recette et le paiement sur la facture suivent, dans la même "
            "opération.", reason="accounting_refused")
    reversal_date = None
    if register == "admin":
        reversal_date = _write_date(args, "reversal_date", required=False)
        if reversal_date is not None:
            _not_future(reversal_date, "reversal_date")
            day = _as_utc(original.get("date"))
            if day is not None and reversal_date.date() < day.date():
                raise ToolArgumentError(
                    "`reversal_date` précède la date de l'écriture originale "
                    f"({date_str(day)}).")
    status_before = original.get("status") or ""

    # Compare-and-set against THIS read (plan rule 3; lot 5b review). Every
    # guard above, and the status_before / status_after reported below, were
    # decided on it — and the status decides what the reversal DOES (both
    # entries annulée, or a reversal en circulation). An entry cleared
    # between this read and the model's transaction (a web « Compenser », a
    # parallel call) used to be reversed on its new status while the result
    # announced the old transition: « annulée » beside a reversal entering
    # en circulation. It is now refused, nothing written.
    read_etag = concurrency.etag_of(original)
    if register == "trust":
        report = comptabilite_service.contrepasser_ecriture_fideicommis(
            tx_id, reason, expected_etag=read_etag)
    else:
        report = comptabilite_service.contrepasser_ecriture_administration(
            tx_id, reason, reversal_date=reversal_date, expected_etag=read_etag)
    if not report["ok"]:
        if report.get("stale"):
            try:
                current = comptabilite_service.lire_ecriture(register, tx_id)
            except Exception:
                current = None
            raise _stale_refusal(
                "reverse_register_entry", _REVERSAL_SUBJECTS[register], current,
                readers=_REVERSAL_READERS[register])
        _raise_register_refusal(report)

    # ── Committed: nothing below may refuse. ───────────────────────────
    row = _trust_register_row if register == "trust" else _admin_register_row
    reversals = [row(r) for r in (report.get("reversals") or [report["reversal"]])]
    original_after = report.get("original") or {}
    payload: dict[str, Any] = {
        "reversed": True,
        "register": register,
        "entity_type": ("trust_transaction" if register == "trust"
                        else "admin_transaction"),
        "entity": row(report["reversal"]),
        "reversals": reversals,
        "original": {
            "id": tx_id,
            "status_before": status_before,
            "status_after": (original_after.get("status_after")
                             or ("annulée" if status_before == "en_circulation"
                                 else status_before)),
        },
        "invoices": [b for b in (_invoice_block(i) for i in
                                 report.get("invoices") or []) if b],
        "warnings": list(report.get("warnings") or []),
    }
    if register == "trust":
        payload["admin_reversals"] = [
            {"admin_transaction_id": r.get("admin_transaction_id") or "",
             "reversal_id": r.get("reversal_id") or ""}
            for r in report.get("admin_reversals") or []
        ]
        cleared_after = report.get("client_cleared_after")
        if cleared_after is None:
            payload["client_cleared_after_cents"] = None
            payload["client_cleared_after_display"] = None
        else:
            _register_money(payload, "client_cleared_after", cleared_after)
    return payload


# ── The replay of an accounting write ───────────────────────────────────
#
# A same-key retry replays the FIRST call's stored result (run_write). Its
# « before » states describe the first call's transition, not this one's —
# this call changed nothing — and the balances in it may have moved since.
# The stored result stays whole (persist is the identity); the replay drops
# what it cannot vouch for and says so (plan lot 5b: « a dedup replay emits
# nullable status_before / invoice_before with a French rejeu warning »).


def _accounting_persist(payload: dict) -> dict:
    return payload


def _accounting_replay(stored: dict) -> dict:
    out = dict(stored)
    if isinstance(out.get("invoice"), dict):
        out["invoice"] = {**out["invoice"], "status_before": None}
    if isinstance(out.get("invoices"), list):
        out["invoices"] = [
            {**i, "status_before": None} if isinstance(i, dict) else i
            for i in out["invoices"]
        ]
    if isinstance(out.get("original"), dict):
        out["original"] = {**out["original"], "status_before": None}
    if "client_balance" in out:
        out["client_balance"] = None
    if "client_cleared_after_cents" in out:
        out["client_cleared_after_cents"] = None
        out["client_cleared_after_display"] = None
    out["warnings"] = [_REPLAY_WARNING] + list(out.get("warnings") or [])
    return out


for _accounting_tool in sorted(ACCOUNTING_WRITE_TOOLS):
    register_persistence_hooks(
        _accounting_tool, persist=_accounting_persist,
        rehydrate=_accounting_replay,
    )
