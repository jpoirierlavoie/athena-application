"""Invoice Firestore CRUD, tax computation, line items, write-offs, and interest notices.

Collections: ``invoices`` (``lineitems`` subcollection) and keyed transactional
counters (Rule 6 exception: ``counters/invoices-{year}``,
``counters/notes-credit-{year}``, ``counters/avis-interets-{year}``).

Creation branches: generated (year-sequential counter) vs. historical import
(keyword-only arguments, never reads or advances the counter). Pre-transaction
validation and calculations live solely in :func:`plan_invoice`.

Retired key exception: ``payment_terms`` is dropped at creation and refused on
draft edits; pre-existing invoices retain it unpurged because updates use
partial ``update()`` calls rather than full-document ``set()``.

Invoice dates are UTC (refused past ``today_utc``, Rule 5) while numbering and
lateness use Montréal calendar days (``today_mtl``). Lateness is derived via
:func:`is_overdue` against :data:`LATENESS_REGIME` (civil holidays only).

``write_offs`` is an append-only event array (no etag, Rule 7) backing credit
notes (``AAAA-NC###``) and bad-debt accounting; standing radiations block new
payments, voiding, manual reopening, and one-shot repair scripts until cancelled.
"""

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from models import aggregation_values, concurrency, db, full_reads, provenance
from models.record_ids import is_addressable_id
from pagination import PAGE_SIZE, decode_cursor, encode_cursor
from security import sanitize
from utils import deadlines
from utils.deadlines import today_mtl, today_utc
from utils.format_fr import format_cents_fr
from utils.logging_setup import (
    log_invoice_event,
    log_invoice_interest,
    log_invoice_write_off,
    log_unexpected,
    sanitize_log_value,
)
from utils.recours import MONTHS, add_period

logger = logging.getLogger(__name__)


# Firestore collection paths
COLLECTION = "invoices"
LINE_ITEMS_SUB = "lineitems"
COUNTERS_COLLECTION = "counters"


class _SourceConflictError(Exception):
    """Raised when a billing source changed concurrently during invoicing."""


class _DuplicateNumberError(Exception):
    """Raised inside the creation transaction when an imported number collides."""


class _OwnCommitLandedError(Exception):
    """Raised on transaction retry when this call's freshly minted invoice id is already written."""


# Returned when create_invoice's transaction raises (uncertain commit state;
# also used on _OwnCommitLandedError so callers keep idempotency and verify).
CREATE_OUTCOME_UNCERTAIN = (
    "L'enregistrement de la facture a échoué d'une façon qui ne permet pas "
    "de savoir si elle a été créée : vérifiez la liste des factures du "
    "dossier avant de réessayer."
)


class _StatusRefused(Exception):
    """Refusal raised inside the status transaction (aborts, never writes).

    ``reason`` is the machine-stable code the observability event carries.
    """

    def __init__(self, message: str, reason: str = "transition_refusee") -> None:
        super().__init__(message)
        self.reason = reason


class _VoidRefused(Exception):
    """Refusal raised inside the void transaction (aborts, never writes).

    ``reason`` is the machine-stable code the observability event carries;
    the French sentence is ``str(exc)``.
    """

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class _DraftRefused(Exception):
    """Refusal raised inside the draft-edit transaction (aborts, never writes).

    ``reason`` is the machine-stable code the observability event carries.
    """

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


# String literals avoid circular import with admin_ledger / trust.
_ADMIN_TRANSACTIONS = "admin_transactions"
_TRUST_TRANSACTIONS = "trust_transactions"

# Allowed keys from caller data; payment state, totals, and number are forced.
_CREATE_DATA_KEYS = frozenset({
    "dossier_id", "dossier_file_number", "dossier_title",
    "client_id", "client_name", "billing_address",
    "date", "due_date", "notes",
    "retainer_applied", "gst_number", "qst_number",
    "legacy_ref",
    "created_via",
})


VALID_STATUSES = ("brouillon", "envoyée", "payée", "en_retard", "annulée")

#: Issued statuses eligible for payment and receivable tracking.
_ISSUED_STATUSES = ("envoyée", "en_retard")

#: Billed revenue statuses for financial statements (pre-tax billed basis).
REVENUE_STATUSES = ("envoyée", "en_retard", "payée")

STATUS_LABELS = {
    "brouillon": "Brouillon",
    "envoyée": "Envoyée",
    "payée": "Payée",
    "en_retard": "En retard",
    "annulée": "Annulée",
}

# « payée » is never set manually through this table (only via payment/write-off
# settlement); « annulée » is offered as a UI edge but routes via void_invoice.
STATUS_TRANSITIONS = {
    "brouillon": ("envoyée", "annulée"),
    "envoyée": ("en_retard", "annulée"),
    "en_retard": ("envoyée", "annulée"),
    "payée": ("envoyée",),
}


def _standing_admin_encaissement(row: dict) -> bool:
    """Return True when an administration receipt still stands (matches admin_ledger.receipt_stands)."""
    return (
        row.get("kind") == "encaissement_facture"
        and row.get("status") != "annulée"
        and not row.get("reversed_by_id")
    )


def _standing_trust_fee_payment(row: dict) -> bool:
    """Return True when a trust fee payment (``virement_honoraires``) still stands."""
    return (
        row.get("purpose") == "virement_honoraires"
        and row.get("status") != "annulée"
        and not row.get("reversed_by_id")
    )


#: Civil holiday regime (art. 61(23) L.i., excluding procedural Dec 26 / Jan 2).
LATENESS_REGIME = deadlines.CIVIL


def _montreal_day(today: object) -> date:
    """Validate that *today* is an explicit Montréal ``date`` (never ``None`` or ``datetime``)."""
    if not isinstance(today, date) or isinstance(today, datetime):
        raise TypeError(
            "today : un jour de calendrier de Montréal "
            "(utils.deadlines.today_mtl()), jamais None ni un instant"
        )
    return today


def is_overdue(invoice: dict, *, today: date) -> bool:
    """Return True when an issued invoice has an unpaid balance past its prorogued due date."""
    _montreal_day(today)
    if invoice.get("status", "") not in _ISSUED_STATUSES:
        return False
    if balance_of(invoice) <= 0:
        return False
    return deadlines.is_past_due(
        invoice.get("due_date"), today=today, regime=LATENESS_REGIME)


def first_overdue_day(invoice: dict) -> Optional[date]:
    """First Montréal day after the prorogued due date, or ``None`` if unreadable."""
    due = deadlines.effective_due(invoice.get("due_date"), regime=LATENESS_REGIME)
    return None if due is None else due + timedelta(days=1)


def days_overdue(invoice: dict, *, today: date) -> int:
    """Days overdue relative to the prorogued due date (0 when not overdue)."""
    if not is_overdue(invoice, today=today):
        return 0
    return (today - first_overdue_day(invoice)).days + 1


def _payment_recorded(invoice: dict) -> bool:
    """Return True when ``amount_paid`` > 0 (absent/None/empty counts as 0; raises if unreadable)."""
    return int(invoice.get("amount_paid", 0) or 0) > 0


def available_transitions(
    invoice: dict,
    *,
    today: date,
    receipts: Optional[list[dict]] = None,
    trust_payments: Optional[list[dict]] = None,
) -> tuple[str, ...]:
    """Single authority for allowed status transitions, shared by UI and ``update_status``.

    Blocks reopening or voiding when payments, standing ledger entries, or
    standing write-offs exist, and restricts ``en_retard`` transitions to
    actual lateness per :func:`is_overdue`.
    """
    _montreal_day(today)
    current = invoice.get("status", "")
    allowed = STATUS_TRANSITIONS.get(current, ())
    if current in _ISSUED_STATUSES:
        overdue = is_overdue(invoice, today=today)
        if current == "envoyée" and not overdue:
            allowed = tuple(s for s in allowed if s != "en_retard")
        if current == "en_retard" and overdue:
            allowed = tuple(s for s in allowed if s != "envoyée")
    paid = _payment_recorded(invoice)
    radiated = current in REVENUE_STATUSES and bool(standing_write_offs(invoice))
    interest_standing = (
        current in REVENUE_STATUSES and bool(standing_interest_charges(invoice))
    )
    if current == "payée" and (paid or radiated):
        allowed = tuple(s for s in allowed if s != "envoyée")
    if (
        paid
        or radiated
        or interest_standing
        or any(_standing_admin_encaissement(r) for r in (receipts or ()))
        or any(_standing_trust_fee_payment(r) for r in (trust_payments or ()))
    ):
        allowed = tuple(s for s in allowed if s != "annulée")
    return allowed

# Tax rates stored as basis points (×100 for GST, ×1000 for QST precision)
GST_RATE_BPS = 500       # 5.00%
QST_RATE_BPS = 9975      # 9.975%


def default_due_date(invoice_date: datetime) -> datetime:
    """Default due date: invoice date plus one calendar month (clamped via add_period)."""
    return add_period(invoice_date, 1, MONTHS)


# Imported historical invoice numbers: free-form from source system, never reshaped,
# bounded because they print on notices, CSV exports, and generated filenames.
IMPORTED_NUMBER_MAX_LENGTH = 32
_IMPORTED_NUMBER_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789"
    " ./-"
)

# Refused above ceiling rather than truncated (prints verbatim on client invoice).
ADJUSTMENT_DESCRIPTION_MAX_LENGTH = 500


def _default_doc() -> dict:
    """Return a dict with every invoice field set to its default value."""
    return {
        "id": "",
        "invoice_number": "",
        "dossier_id": "",
        "dossier_file_number": "",
        "dossier_title": "",
        "client_id": "",
        "client_name": "",
        "billing_address": {
            "name": "",
            "street": "",
            "unit": "",
            "city": "",
            "province": "QC",
            "postal_code": "",
        },
        "date": None,
        "due_date": None,
        "status": "brouillon",
        # Financials (all in cents)
        "subtotal_fees": 0,
        "subtotal_expenses": 0,
        "subtotal": 0,
        "gst_rate": GST_RATE_BPS,
        "gst_amount": 0,
        "qst_rate": QST_RATE_BPS,
        "qst_amount": 0,
        "total": 0,
        "retainer_applied": 0,
        "amount_due": 0,
        # amount_due is frozen at issuance; live balance is derived via balance_of.
        "amount_paid": 0,          # cents, 0 ≤ amount_paid ≤ total
        "paid_date": None,         # date-only at midnight UTC; None = unpaid
        "gst_number": "",
        "qst_number": "",
        "notes": "",
        # Originating system identifier for idempotent historical imports.
        "legacy_ref": "",
        # Set solely by create_invoice when invoice_number is supplied.
        "imported": False,
        "created_at": None,
        "updated_at": None,
        "etag": "",
    }


def _default_line_item() -> dict:
    """Return a dict with every line item field set to its default value."""
    return {
        "id": "",
        "type": "fee",
        "source_id": "",
        "date": None,
        "description": "",
        "hours": None,
        "rate": None,
        "amount": 0,
        "taxable": True,
    }


def _sanitize_data(data: dict) -> dict:
    """Sanitize all string values in *data*."""
    out: dict = {}
    for key, val in data.items():
        if isinstance(val, str):
            out[key] = sanitize(val, max_length=2000)
        elif isinstance(val, dict):
            out[key] = _sanitize_data(val)
        else:
            out[key] = val
    return out


def _validate(data: dict) -> list[str]:
    """Return a list of validation error messages (empty = valid)."""
    errors: list[str] = []

    if not data.get("dossier_id", "").strip():
        errors.append("Un dossier doit être associé à cette facture.")

    if not data.get("date"):
        errors.append("La date de la facture est requise.")

    return errors


def compute_totals(line_items: list[dict]) -> dict:
    """Compute subtotals, taxes, and total in integer cents (Decimal rounding, Rule 4)."""
    subtotal_fees = 0
    subtotal_expenses = 0
    taxable_amount = 0

    for item in line_items:
        amt = item.get("amount", 0)
        if item.get("type") == "fee":
            subtotal_fees += amt
        else:
            subtotal_expenses += amt
        if item.get("taxable", True):
            taxable_amount += amt

    subtotal = subtotal_fees + subtotal_expenses

    # Tax computation with Decimal (QST is NOT compounded on GST since 2013)
    taxable_dec = Decimal(taxable_amount)
    gst_amount = int(
        (taxable_dec * Decimal("0.05")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )
    qst_amount = int(
        (taxable_dec * Decimal("0.09975")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )

    total = subtotal + gst_amount + qst_amount

    return {
        "subtotal_fees": subtotal_fees,
        "subtotal_expenses": subtotal_expenses,
        "subtotal": subtotal,
        "gst_amount": gst_amount,
        "qst_amount": qst_amount,
        "total": total,
    }


def _scan_max_invoice_seq(prefix: str) -> int:
    """Return highest existing invoice sequence for *prefix* to seed a new year's counter."""
    max_seq = 0
    for doc in db.collection(COLLECTION).stream():
        num = doc.to_dict().get("invoice_number", "")
        if num.startswith(prefix):
            try:
                max_seq = max(max_seq, int(num[len(prefix):]))
            except (ValueError, IndexError):
                continue
    return max_seq


# Canonical sequence: YYYY-FNNN on the Montréal calendar year (today_mtl),
# allocated atomically inside create_invoice's transaction from
# counters/invoices-{year} (never reused; imported numbers bypass the counter).


def _invoice_counter_ref(year: str):
    """Document ref for *year*'s « YYYY-F » counter."""
    return db.collection(COUNTERS_COLLECTION).document(f"invoices-{year}")


def _counter_seed(counter_ref, prefix: str) -> int:
    """Return max existing sequence if *counter_ref* is absent, else 0.

    Read outside the invoice transaction (full-collection stream); concurrent
    first-of-year creations contend on the absent counter so retries re-read it.
    Raises on read failure so a number can never be guessed.
    """
    if counter_ref.get().exists:
        return 0
    return _scan_max_invoice_seq(prefix)


def _next_invoice_number(counter_snapshot, seed: int, prefix: str) -> tuple[str, int]:
    """``(number, next_seq)`` from the counter as read INSIDE the transaction."""
    current = (
        int((counter_snapshot.to_dict() or {}).get("seq", 0))
        if counter_snapshot.exists else 0
    )
    next_seq = max(current, seed) + 1
    return f"{prefix}{next_seq:03d}", next_seq


def billing_address_from(partie: dict) -> dict:
    """Snapshot billing address from *partie* (single authority for web and MCP).

    Natural persons use ``uses_work_block`` (personal first unless professional
    role); organizations use work address first with personal fallback. Returns
    ``{name, street, unit, city, province, postal_code}`` (province defaults to ``QC``).
    """
    from models.partie import display_name
    from utils.template_fields import uses_work_block

    name = display_name(partie)
    if partie.get("type") != "organization":
        work = uses_work_block(partie)
    else:
        work = bool(partie.get("work_address_street"))
    if work:
        return {
            "name": name,
            "street": partie.get("work_address_street", ""),
            "unit": partie.get("work_address_unit", ""),
            "city": partie.get("work_address_city", ""),
            "province": partie.get("work_address_province", "QC"),
            "postal_code": partie.get("work_address_postal_code", ""),
        }
    return {
        "name": name,
        "street": partie.get("address_street", ""),
        "unit": partie.get("address_unit", ""),
        "city": partie.get("address_city", ""),
        "province": partie.get("address_province", "QC"),
        "postal_code": partie.get("address_postal_code", ""),
    }


def _is_live_sequence_number(number: str) -> bool:
    """Return True when *number* shares the active Montréal-year counter prefix.

    Matches the whole prefix (like ``_scan_max_invoice_seq``, since ``int()``
    strips whitespace); protects the live year's counter from collisions.
    """
    return number.startswith(f"{today_mtl().strftime('%Y')}-F")


def invoice_number_exists(number: str) -> bool:
    """Return True when an invoice already bears *number* (fail-closed; raises on error)."""
    wanted = (number or "").strip()
    if not wanted:
        return False
    docs = list(
        db.collection(COLLECTION)
        .where(filter=FieldFilter("invoice_number", "==", wanted))
        .limit(1)
        .stream()
    )
    return bool(docs)


def _clean_imported_number(raw: object) -> tuple[str, list[str]]:
    """Validate a historical invoice number (refused if invalid, never truncated via sanitize)."""
    if not isinstance(raw, str):
        return "", ["Le numéro de facture importé doit être une chaîne."]
    number = raw.strip()
    if not number:
        return "", ["Le numéro de facture importé est requis."]
    if len(number) > IMPORTED_NUMBER_MAX_LENGTH:
        return "", [
            "Le numéro de facture importé dépasse "
            f"{IMPORTED_NUMBER_MAX_LENGTH} caractères. Il n'est jamais "
            "tronqué : corrigez-le."
        ]
    bad = sorted({c for c in number if c not in _IMPORTED_NUMBER_CHARS})
    if bad:
        return "", [
            "Le numéro de facture importé contient des caractères non "
            f"admis : {' '.join(bad)}. Lettres, chiffres, espace, point, "
            "barre oblique et trait d'union seulement."
        ]
    if _is_live_sequence_number(number):
        year = today_mtl().strftime("%Y")
        return "", [
            f"« {number} » appartient à la numérotation courante de Pallas "
            f"Athéna ({year}-F…) : un numéro importé ne peut pas emprunter "
            "le millésime en cours, sinon le compteur le réattribuerait plus "
            "tard."
        ]
    return number, []


def _adjustment_line_item(adjustment: dict) -> tuple[Optional[dict], list[str]]:
    """Build a named ``fee`` adjustment line (no ``source_id``) for legacy total reconciliation."""
    if not isinstance(adjustment, dict):
        return None, ["L'ajustement doit être un objet."]

    amount = adjustment.get("amount_cents")
    if not isinstance(amount, int) or isinstance(amount, bool):
        return None, ["`adjustment.amount_cents` doit être un entier de cents."]
    if amount == 0:
        return None, [
            "Un ajustement de 0 $ n'explique rien : retirez-le, ou donnez le "
            "montant réel de l'écart."
        ]

    raw_description = adjustment.get("description")
    if not isinstance(raw_description, str) or not raw_description.strip():
        return None, [
            "`adjustment.description` est requise : l'écart doit être nommé "
            "sur la facture (« Remise de courtoisie », « Arrondi »…)."
        ]
    description = raw_description.strip()
    if len(description) > ADJUSTMENT_DESCRIPTION_MAX_LENGTH:
        return None, [
            "`adjustment.description` dépasse "
            f"{ADJUSTMENT_DESCRIPTION_MAX_LENGTH} caractères."
        ]
    # Length is already refused above, so this can only strip markup — it can
    # never truncate a description the caller believed was stored whole.
    description = sanitize(description, max_length=ADJUSTMENT_DESCRIPTION_MAX_LENGTH)
    if not description:
        return None, ["`adjustment.description` est vide après nettoyage."]

    taxable = adjustment.get("taxable", True)
    if not isinstance(taxable, bool):
        return None, ["`adjustment.taxable` doit être un booléen."]

    return {
        **_default_line_item(),
        "id": str(uuid.uuid4()),
        "type": "fee",
        "source_id": "",
        "date": None,
        "description": description,
        "hours": None,
        "rate": None,
        "amount": amount,
        "taxable": taxable,
    }, []


@dataclass
class InvoicePlan:
    """Pre-transaction invoice build plan computed by :func:`plan_invoice` (shared by preview and write)."""

    line_items: list[dict] = field(default_factory=list)
    valid_entry_ids: list[str] = field(default_factory=list)
    valid_expense_ids: list[str] = field(default_factory=list)
    # etag captured at pre-read time; the transaction re-checks it so a
    # concurrent content edit (hours/amount) aborts instead of snapshotting
    # a stale value into the line items.
    expected_etags: dict[str, str] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    totals: dict = field(default_factory=dict)
    retainer_applied: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    refusal_reason: str = ""
    due_date: Optional[datetime] = None

    def refuse(self, errors: list[str], reason: str) -> "InvoicePlan":
        self.errors = list(errors)
        self.refusal_reason = reason
        return self


#: Where the firm's GST/QST registration numbers are entered — named by
#: every refusal that needs them, so the lawyer knows the one fix.
SETTINGS_TAX_NUMBERS_PATH = "« Paramètres → Profil du cabinet »"


def number_year_warning(invoice_date: object, number: str) -> str:
    """Return a French warning when generated ``YYYY-F…`` sequence year differs from *invoice_date*'s year.

    Numbering follows the Montréal year of issuance (``today_mtl``); linear string check (no regex).
    """
    number = (number or "").strip()
    if not (len(number) >= 6 and number[:4].isdigit() and number[4:6] == "-F"):
        return ""
    when = invoice_date.date() if isinstance(invoice_date, datetime) else invoice_date
    if not isinstance(when, date) or str(when.year) == number[:4]:
        return ""
    return (
        f"La facture est datée de {when.year}, mais son numéro suit l'année "
        f"de son émission ({number[:4]}-F…) : un numéro de facture suit "
        "toujours l'année où la facture est créée, jamais sa date. Vérifiez "
        "la date avant d'envoyer la facture."
    )


def _calendar_day(value: object) -> Optional[date]:
    """The UTC calendar date of a date-only field (stored at midnight UTC)."""
    if isinstance(value, datetime):
        return (value.astimezone(timezone.utc) if value.tzinfo else value).date()
    if isinstance(value, date):
        return value
    return None


def issuance_refusals(
    merged: dict,
    totals: dict,
    *,
    generated: bool,
    client: Optional[dict],
) -> list[tuple[str, str]]:
    """Return ``[(French refusal, machine reason), ...]`` blocking issuance (empty if valid).

    Both paths refuse a non-blank ``client_id`` that does not resolve (frozen billing
    address cannot be empty). The generated path also requires a client, billing
    address, registration numbers for any non-zero tax, and ``due_date >= date``.
    """
    out: list[tuple[str, str]] = []
    client_id = str(merged.get("client_id") or "").strip()
    if client_id and client is None:
        out.append((
            "Le client du dossier est introuvable : l'adresse de facturation, "
            "figée sur la facture, serait vide. Corrigez les parties du "
            "dossier, puis recréez la facture. Rien n'a été créé.",
            "client_introuvable",
        ))
    if not generated:
        return out
    if not client_id:
        out.append((
            "Le dossier n'a aucun client : une facture ne s'émet qu'au client "
            "d'un dossier. Ajoutez le client au dossier, puis recréez la "
            "facture. Rien n'a été créé.",
            "aucun_client",
        ))
    elif client is not None:
        if not str(merged.get("client_name") or "").strip():
            out.append((
                "Le nom du client du dossier est vide : il s'imprime sur la "
                "facture et au journal des honoraires. Corrigez la fiche du "
                "dossier, puis recréez la facture. Rien n'a été créé.",
                "nom_client_vide",
            ))
        billing = merged.get("billing_address") or {}
        if not str(billing.get("name") or "").strip():
            out.append((
                "L'adresse de facturation du client n'a pas pu être établie "
                "(lecture de sa fiche impossible) : rien n'a été créé. "
                "Réessayez dans un instant.",
                "adresse_non_etablie",
            ))
    for amount_key, number_key, label, reason in (
        ("gst_amount", "gst_number", "TPS", "numero_tps_vide"),
        ("qst_amount", "qst_number", "TVQ", "numero_tvq_vide"),
    ):
        if (int(totals.get(amount_key) or 0) > 0
                and not str(merged.get(number_key) or "").strip()):
            out.append((
                f"Le numéro d'inscription {label} du cabinet est vide : une "
                f"facture qui porte la {label} doit l'indiquer. Saisissez-le "
                f"dans {SETTINGS_TAX_NUMBERS_PATH}, puis recréez la facture. "
                "Rien n'a été créé.",
                reason,
            ))
    invoice_day = _calendar_day(merged.get("date"))
    due_day = _calendar_day(merged.get("due_date"))
    if invoice_day and due_day and due_day < invoice_day:
        out.append((
            f"La date d'échéance ({due_day.isoformat()}) précède la date de la "
            f"facture ({invoice_day.isoformat()}). Rien n'a été créé.",
            "echeance_anterieure",
        ))
    return out


def invoice_document_from(data: Optional[dict]) -> dict:
    """Build sanitized base invoice document from *data* using ``_CREATE_DATA_KEYS`` only."""
    return {
        **_default_doc(),
        **_sanitize_data(
            {k: v for k, v in (data or {}).items() if k in _CREATE_DATA_KEYS}
        ),
    }


def _read_client_strict(client_id: str) -> Optional[dict]:
    """Read partie *client_id* strictly (raises on failure so outages never read as missing)."""
    from models import partie as partie_model

    snap = db.collection(partie_model.COLLECTION).document(client_id).get()
    return (snap.to_dict() or {}) if snap.exists else None


def plan_invoice(
    dossier_id: str,
    entry_ids: list[str],
    expense_ids: list[str],
    merged: dict,
    *,
    generated: bool,
    require_all_sources: bool,
    adjustment: Optional[dict] = None,
    expected_total: Optional[int] = None,
) -> InvoicePlan:
    """Run all pre-transaction validation, source selection, totals, and issuance checks.

    Shared by :func:`create_invoice` and previews so neither can drift. Reads
    sources and the client strictly without writing or allocating counters; on
    the generated path, ``retainer_applied`` is forced to 0 (retainers apply
    after issuance via trust fee payments) and non-billable time is excluded.
    """
    from models.time_entry import get_time_entry
    from models.expense import get_expense

    plan = InvoicePlan()
    entry_ids = list(entry_ids or [])
    expense_ids = list(expense_ids or [])

    errors = _validate(merged)
    if not entry_ids and not expense_ids:
        errors.append("Sélectionnez au moins une entrée de temps ou une dépense.")
    if errors:
        return plan.refuse(errors, "validation")

    # Date-only upper bound is UTC today (Rule 5).
    invoice_day = _calendar_day(merged.get("date"))
    if invoice_day is None:
        # _validate saw a value, but not a date: refused, never judged.
        return plan.refuse([
            "La date de la facture est illisible : elle doit être une date. "
            "Rien n'a été créé."
        ], "validation")
    if invoice_day > today_utc():
        return plan.refuse([
            f"La date de la facture ({invoice_day.isoformat()}) est "
            "postérieure à aujourd'hui : une facture ne se date jamais dans "
            "l'avenir. Rien n'a été créé."
        ], "date_future")
    plan.due_date = merged.get("due_date") or default_due_date(merged["date"])

    for eid in entry_ids:
        entry = get_time_entry(eid)
        if not entry:
            # Fail-open reader turns outages into None, indistinguishable from missing.
            plan.skipped[eid] = "introuvable ou illisible"
            continue
        if entry.get("invoiced"):
            billed_on = entry.get("invoice_id") or ""
            plan.skipped[eid] = (
                f"déjà facturée (facture {billed_on})" if billed_on
                else "déjà facturée"
            )
            continue
        if entry.get("dossier_id") != dossier_id:
            plan.skipped[eid] = "rattachée à un autre dossier"
            continue
        if generated and entry.get("billable") is False:
            plan.skipped[eid] = "non facturable"
            continue
        plan.valid_entry_ids.append(eid)
        plan.expected_etags[eid] = entry.get("etag", "")
        plan.line_items.append({
            **_default_line_item(),
            "id": str(uuid.uuid4()),
            "type": "fee",
            "source_id": eid,
            "date": entry.get("date"),
            "description": entry.get("description", ""),
            "hours": entry.get("hours", 0),
            "rate": entry.get("rate", 0),
            "amount": entry.get("amount", 0),
            "taxable": True,
        })

    for eid in expense_ids:
        expense = get_expense(eid)
        if not expense:
            plan.skipped[eid] = "introuvable ou illisible"
            continue
        if expense.get("invoiced"):
            billed_on = expense.get("invoice_id") or ""
            plan.skipped[eid] = (
                f"déjà facturé (facture {billed_on})" if billed_on
                else "déjà facturé"
            )
            continue
        if expense.get("dossier_id") != dossier_id:
            plan.skipped[eid] = "rattaché à un autre dossier"
            continue
        plan.valid_expense_ids.append(eid)
        plan.expected_etags[eid] = expense.get("etag", "")
        plan.line_items.append({
            **_default_line_item(),
            "id": str(uuid.uuid4()),
            "type": "expense",
            "source_id": eid,
            "date": expense.get("date"),
            "description": expense.get("description", ""),
            "hours": None,
            "rate": None,
            "amount": expense.get("amount", 0),
            "taxable": expense.get("taxable", True),
        })

    if require_all_sources:
        # Reject duplicate IDs before building lines so fees cannot double.
        for label, ids in (
            ("time_entry_ids", entry_ids),
            ("expense_ids", expense_ids),
        ):
            seen: set[str] = set()
            dupes: set[str] = set()
            for source_id in ids:
                if source_id in seen:
                    dupes.add(source_id)
                seen.add(source_id)
            if dupes:
                return plan.refuse([
                    f"`{label}` contient des identifiants en double : "
                    + ", ".join(sorted(dupes))
                    + ". Chaque source ne peut être facturée qu'une fois."
                ], "ids_en_double")
        if plan.skipped:
            grouped: dict[str, list[str]] = {}
            for sid, reason in plan.skipped.items():
                grouped.setdefault(reason, []).append(sid)
            details = " ; ".join(
                f"{reason} : {', '.join(sorted(ids))}"
                for reason, ids in sorted(grouped.items())
            )
            return plan.refuse([
                f"Sources inutilisables (rien n'a été écrit) — {details}."
            ], "sources_inutilisables")

    if not plan.line_items:
        return plan.refuse(["Aucune entrée valide sélectionnée."], "aucune_ligne")

    if adjustment is not None:
        adjustment_item, adjustment_errors = _adjustment_line_item(adjustment)
        if adjustment_errors:
            return plan.refuse(adjustment_errors, "ajustement")
        plan.line_items.append(adjustment_item)

    totals = compute_totals(plan.line_items)
    plan.totals = totals

    if expected_total is not None:
        if not isinstance(expected_total, int) or isinstance(expected_total, bool):
            return plan.refuse(
                ["`expected_total` doit être un entier de cents."], "total_attendu"
            )
        if expected_total != totals["total"]:
            gap = totals["total"] - expected_total
            supplied = len(entry_ids) + len(expense_ids)
            return plan.refuse([
                f"Le total reconstitué ({totals['total']} ¢) ne correspond "
                f"pas au total attendu ({expected_total} ¢) — écart "
                f"{gap:+d} ¢. Calculé : honoraires {totals['subtotal_fees']} ¢, "
                f"déboursés {totals['subtotal_expenses']} ¢, "
                f"TPS {totals['gst_amount']} ¢, TVQ {totals['qst_amount']} ¢, "
                f"sur {len(plan.line_items)} ligne(s) retenue(s) pour {supplied} "
                "source(s) fournie(s). Aucune facture n'a été créée."
            ], "total_attendu")

    retainer_applied = merged.get("retainer_applied", 0)
    if generated:
        if retainer_applied not in (0, None, False):
            plan.warnings.append(
                "La provision indiquée n'a pas été déduite : sur une facture "
                "émise ici, une provision s'impute APRÈS l'envoi, par un "
                "« paiement d'honoraires » tiré du fidéicommis — la déduire "
                "aussi à la création compterait deux fois le même argent."
            )
        plan.retainer_applied = 0
    else:
        # Retainer must stay within [0, total] so amount_due can never go
        # negative.
        if (
            not isinstance(retainer_applied, int)
            or isinstance(retainer_applied, bool)
            or retainer_applied < 0
            or retainer_applied > totals["total"]
        ):
            return plan.refuse([
                "La provision appliquée doit être comprise entre 0 $ et le "
                "total de la facture."
            ], "provision_hors_bornes")
        plan.retainer_applied = retainer_applied

    client_id = str(merged.get("client_id") or "").strip()
    client = None
    if client_id:
        try:
            client = _read_client_strict(client_id)
        except Exception:
            log_unexpected("plan_invoice: client read failed")
            return plan.refuse([
                "Impossible de vérifier le client du dossier (lecture "
                "impossible). Rien n'a été créé : réessayez dans un instant."
            ], "client_illisible")
    refusals = issuance_refusals(merged, totals, generated=generated, client=client)
    if refusals:
        return plan.refuse([m for m, _ in refusals], refusals[0][1])

    if generated:
        warning = number_year_warning(
            merged.get("date"), f"{today_mtl().strftime('%Y')}-F"
        )
        if warning:
            plan.warnings.append(warning)
    return plan


def create_invoice(
    dossier_id: str,
    selected_entry_ids: list[str],
    selected_expense_ids: list[str],
    data: dict,
    *,
    invoice_number: Optional[str] = None,
    expected_total: Optional[int] = None,
    require_all_sources: bool = False,
    adjustment: Optional[dict] = None,
) -> tuple[Optional[dict], list[str]]:
    """Create an invoice and line items in one Firestore transaction (generated or historical import).

    Pre-transaction validation and source selection delegate to :func:`plan_invoice`.
    Keyword-only *invoice_number*, *expected_total*, *require_all_sources*, and
    *adjustment* drive historical imports without touching the year counter; failed
    commits with unknown outcome return :data:`CREATE_OUTCOME_UNCERTAIN`. Initial
    payment state is forced unpaid (``brouillon``).
    """
    from models.time_entry import COLLECTION as TE_COLLECTION
    from models.expense import COLLECTION as EXP_COLLECTION

    merged = invoice_document_from(data)

    plan = plan_invoice(
        dossier_id, selected_entry_ids, selected_expense_ids, merged,
        generated=invoice_number is None,
        require_all_sources=require_all_sources,
        adjustment=adjustment,
        expected_total=expected_total,
    )
    if plan.errors:
        log_invoice_event("invoice_refused", "", outcome="refused",
                          operation="create", reason=plan.refusal_reason,
                          dossier_id=dossier_id)
        return None, plan.errors

    now = datetime.now(timezone.utc)
    invoice_id = str(uuid.uuid4())
    line_items = plan.line_items
    valid_entry_ids = plan.valid_entry_ids
    valid_expense_ids = plan.valid_expense_ids
    expected_etags = plan.expected_etags
    totals = plan.totals
    retainer_applied = plan.retainer_applied

    # Resolve numbering after plan_invoice passes; keep `invoice_number` unbound
    # so the transaction closure knows whether to run the import uniqueness check.
    counter_ref = None
    number_prefix = ""
    seed = 0
    if invoice_number is None:
        # Allocate inside the transaction; only read seed outside. Abort on failure.
        year = today_mtl().strftime("%Y")
        number_prefix = f"{year}-F"
        counter_ref = _invoice_counter_ref(year)
        try:
            seed = _counter_seed(counter_ref, number_prefix)
        except Exception:
            log_unexpected("create_invoice: invoice number seeding failed")
            return None, [
                "Impossible de générer le numéro de facture. Veuillez réessayer."
            ]
        resolved_number = ""  # decided inside the transaction
    else:
        resolved_number, number_errors = _clean_imported_number(invoice_number)
        if number_errors:
            log_invoice_event("invoice_refused", "", outcome="refused",
                              operation="create", reason="numero_importe_refuse",
                              dossier_id=dossier_id)
            return None, number_errors

    merged.update({
        "id": invoice_id,
        "invoice_number": resolved_number,
        "dossier_id": dossier_id,
        **totals,
        "gst_rate": GST_RATE_BPS,
        "qst_rate": QST_RATE_BPS,
        "retainer_applied": retainer_applied,
        "amount_due": totals["total"] - retainer_applied,
        "status": "brouillon",
        "amount_paid": 0,
        "paid_date": None,
        "imported": invoice_number is not None,
    })
    provenance.stamp_create(merged, now)
    merged["due_date"] = plan.due_date

    invoice_ref = db.collection(COLLECTION).document(invoice_id)
    source_refs = [
        db.collection(TE_COLLECTION).document(eid) for eid in valid_entry_ids
    ] + [
        db.collection(EXP_COLLECTION).document(eid) for eid in valid_expense_ids
    ]

    transaction = db.transaction()

    @firestore.transactional
    def _txn_create(txn: firestore.Transaction) -> None:
        # Firestore requires all reads before all writes. Re-read sources for concurrency.
        for ref in source_refs:
            snap = ref.get(transaction=txn)
            src = snap.to_dict() if snap.exists else None
            if src and src.get("invoice_id") == invoice_id:
                # Retry over an earlier commit from this call that already landed.
                raise _OwnCommitLandedError(ref.id)
            if (
                not src
                or src.get("invoiced")
                or src.get("dossier_id") != dossier_id
                or src.get("etag", "") != expected_etags.get(ref.id, "")
            ):
                raise _SourceConflictError(ref.id)

        # Single-field uniqueness check on imports (automatic index).
        if invoice_number is not None:
            clash = list(
                db.collection(COLLECTION)
                .where(filter=FieldFilter("invoice_number", "==", resolved_number))
                .limit(1)
                .stream(transaction=txn)
            )
            if clash:
                if clash[0].id == invoice_id:
                    raise _OwnCommitLandedError(invoice_id)
                raise _DuplicateNumberError(resolved_number)

        # Read counter last so conflicts abort before touching it.
        next_seq = 0
        if counter_ref is not None:
            number, next_seq = _next_invoice_number(
                counter_ref.get(transaction=txn), seed, number_prefix
            )
            merged["invoice_number"] = number

        if counter_ref is not None:
            txn.set(counter_ref, {"seq": next_seq, "updated_at": now})
        txn.set(invoice_ref, merged)
        for item in line_items:
            txn.set(
                invoice_ref.collection(LINE_ITEMS_SUB).document(item["id"]),
                item,
            )
        for ref in source_refs:
            txn.update(ref, {
                "invoiced": True,
                "invoice_id": invoice_id,
                **provenance.update_fields(now),
            })

    try:
        _txn_create(transaction)
    except _OwnCommitLandedError:
        log_unexpected("create_invoice: an earlier attempt of the "
                       "transaction landed", exc_info=False,
                       dossier_id=dossier_id)
        return None, [CREATE_OUTCOME_UNCERTAIN]
    except _SourceConflictError:
        log_invoice_event("invoice_refused", "", outcome="refused",
                          operation="create", reason="source_modifiee",
                          dossier_id=dossier_id)
        return None, [
            "Certaines entrées sélectionnées ont été modifiées ou facturées entre-temps. Veuillez réessayer."
        ]
    except _DuplicateNumberError as exc:
        log_invoice_event("invoice_refused", "", outcome="refused",
                          operation="create", reason="numero_existant",
                          dossier_id=dossier_id)
        return None, [
            f"Le numéro de facture « {exc} » existe déjà dans Pallas Athéna. "
            "Une facture importée conserve son numéro d'origine : vérifiez "
            "s'il n'a pas déjà été repris."
        ]
    # Fail closed on uncertain transaction errors: commit may have landed.
    except Exception:
        log_unexpected("create_invoice: transaction failed")
        return None, [CREATE_OUTCOME_UNCERTAIN]
    provenance.note_commit(COLLECTION, invoice_id)
    log_invoice_event(
        "invoice_created", invoice_id,
        dossier_id=dossier_id,
        source_count=len(valid_entry_ids) + len(valid_expense_ids),
        generated_number=invoice_number is None,
    )

    return merged, []


def get_invoice(invoice_id: str) -> Optional[dict]:
    """Fetch a single invoice by ID (without line items)."""
    if not is_addressable_id(invoice_id):
        return None
    try:
        doc = db.collection(COLLECTION).document(invoice_id).get()
        if doc.exists:
            return doc.to_dict()
    except Exception as exc:
        logger.warning("get_invoice failed for %s: %s", sanitize_log_value(invoice_id), exc)
    return None


def get_invoice_strict(invoice_id: str) -> Optional[dict]:
    """Fetch invoice strictly (raises on read errors; document id authoritative for ``id``)."""
    if not is_addressable_id(invoice_id):
        return None
    snap = db.collection(COLLECTION).document(invoice_id).get()
    if not snap.exists:
        return None
    return {**(snap.to_dict() or {}), "id": snap.id}


def get_invoice_with_items(invoice_id: str) -> tuple[Optional[dict], list[dict]]:
    """Fetch an invoice and all its line items. Returns (invoice, items)."""
    invoice = get_invoice(invoice_id)
    if not invoice:
        return None, []

    items: list[dict] = []
    try:
        docs = (
            db.collection(COLLECTION)
            .document(invoice_id)
            .collection(LINE_ITEMS_SUB)
            .stream()
        )
        items = [d.to_dict() for d in docs]
        items.sort(
            key=lambda i: i.get("date") or datetime.min.replace(tzinfo=timezone.utc)
        )
    except Exception as exc:
        logger.warning(
            "get_invoice_with_items: line items load failed for %s: %s",
            sanitize_log_value(invoice_id), exc,
        )

    return invoice, items


def get_invoice_with_items_strict(
    invoice_id: str,
) -> tuple[Optional[dict], list[dict]]:
    """Fetch invoice and line items strictly (raises on read errors rather than returning empty items)."""
    if not isinstance(invoice_id, str) or not invoice_id or "/" in invoice_id:
        return None, []
    invoice_ref = db.collection(COLLECTION).document(invoice_id)
    snap = invoice_ref.get()
    if not snap.exists:
        return None, []
    items = [d.to_dict() or {} for d in invoice_ref.collection(LINE_ITEMS_SUB).stream()]
    items.sort(
        key=lambda i: i.get("date") or datetime.min.replace(tzinfo=timezone.utc)
    )
    return snap.to_dict() or {}, items


def line_items_missing(invoice: dict, items: list[dict]) -> bool:
    """Return True when *invoice* has a non-zero subtotal yet zero line items were read."""
    return not items and int(invoice.get("subtotal", 0) or 0) != 0


def list_line_items(invoice_id: str) -> list[dict]:
    """Fetch line items for *invoice_id* without reading the invoice (fails open to ``[]``)."""
    try:
        docs = (
            db.collection(COLLECTION)
            .document(invoice_id)
            .collection(LINE_ITEMS_SUB)
            .stream()
        )
        return [d.to_dict() for d in docs]
    except Exception as exc:
        logger.warning(
            "list_line_items failed for %s: %s",
            sanitize_log_value(invoice_id), exc,
        )
        return []


def expense_split(invoice: dict, line_items: list[dict]) -> tuple[int, int]:
    """Return ``(taxable_cents, non_taxable_cents)`` anchored to stored ``subtotal_expenses``.

    Carves out non-taxable items so missing/unreadable items default under taxable and
    both columns always sum back to ``subtotal_expenses``.
    """
    non_taxable = sum(
        int(i.get("amount") or 0)
        for i in line_items
        if i.get("type") != "fee" and not i.get("taxable", True)
    )
    total_expenses = int(invoice.get("subtotal_expenses") or 0)
    return total_expenses - non_taxable, non_taxable


def list_invoices(
    status_filter: Optional[str] = None,
    dossier_id: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
) -> list[dict]:
    """Return invoices, optionally filtered."""
    try:
        query = db.collection(COLLECTION)

        if dossier_id:
            query = query.where(filter=FieldFilter("dossier_id", "==", dossier_id))

        results = [doc.to_dict() for doc in query.stream()]

        if status_filter:
            results = [r for r in results if r.get("status") == status_filter]

        if date_from:
            results = [r for r in results if r.get("date") and r["date"] >= date_from]
        if date_to:
            results = [r for r in results if r.get("date") and r["date"] <= date_to]

        results.sort(
            key=lambda e: e.get("date") or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )

        return results
    except Exception:
        return []


def list_invoices_strict(transaction) -> list[dict]:
    """Stream all invoices strictly via ``models/full_reads`` (raises on read/cap errors)."""
    return full_reads.stream_all(db.collection(COLLECTION), transaction=transaction)


def list_client_invoices_strict(
    partie_id: str, dossier_ids: list[str],
) -> list[dict]:
    """Fetch invoices attributable to *partie_id* strictly using single-field equality indexes."""
    if not partie_id:
        raise ValueError("list_client_invoices_strict needs a partie id")
    by_id: dict[str, dict] = {}
    q_client = db.collection(COLLECTION).where(
        filter=FieldFilter("client_id", "==", partie_id)
    )
    for inv in full_reads.stream_all(q_client, transaction=None):
        iid = inv.get("id")
        if iid:
            by_id[iid] = inv
    for did in {d for d in dossier_ids if d}:
        q_dossier = db.collection(COLLECTION).where(
            filter=FieldFilter("dossier_id", "==", did)
        )
        for inv in full_reads.stream_all(q_dossier, transaction=None):
            iid = inv.get("id")
            if not iid or iid in by_id:
                continue
            if not str(inv.get("client_id") or "").strip():
                by_id[iid] = inv
    return list(by_id.values())


def list_sent_invoices_strict() -> list[dict]:
    """Stream all ``envoyée`` invoices strictly (single-field index; authoritative ``id``)."""
    return full_reads.stream_all(
        db.collection(COLLECTION).where(
            filter=FieldFilter("status", "==", "envoyée")),
        transaction=None,
    )


#: Max invoices marked ``en_retard`` per sweep run (within Gunicorn request timeout; remainder deferred).
OVERDUE_SWEEP_CAP = 100


def overdue_among(
    invoices: list[dict], *, today: date,
) -> tuple[list[dict], list[str]]:
    """Return ``(overdue_sorted_oldest_first, unjudged_ids)`` for *today* (Montréal).

    Unreadable balances are logged with invoice id, exception class, and field name
    only (never a traceback quoting stored values).
    """
    _montreal_day(today)
    late: list[dict] = []
    unjudged: list[str] = []
    for invoice in invoices:
        try:
            overdue = is_overdue(invoice, today=today)
        except Exception as exc:
            # Never log traceback: int() error messages quote stored amounts.
            fields = {"invoice_id": str(invoice.get("id") or ""),
                      "error_type": type(exc).__name__}
            unreadable = unreadable_balance_field(invoice)
            if unreadable is not None:
                fields["field"] = unreadable
            log_unexpected("invoice lateness unreadable", exc_info=False,
                           **fields)
            unjudged.append(str(invoice.get("id") or ""))
            continue
        if overdue:
            late.append(invoice)
    late.sort(key=lambda inv: (first_overdue_day(inv), str(inv.get("id") or "")))
    return late, unjudged


def normalize_reference(reference: str) -> str:
    """Normalize external/legacy invoice reference: drop ``facture:``, keep ASCII alnum uppercase (linear, no regex)."""
    text = str(reference or "").strip()
    if text.lower().startswith("facture:"):
        text = text[len("facture:"):]
    return "".join(ch for ch in text if ch.isascii() and ch.isalnum()).upper()


def is_imported(invoice: dict) -> bool:
    """Return True if *invoice* was imported (matches ``mcp.import_audit.is_imported``)."""
    invoice = invoice or {}
    marker = invoice.get("imported")
    if isinstance(marker, bool):
        return marker
    if str(invoice.get("legacy_ref") or "").strip():
        return True
    return str(invoice.get("created_via") or "") == "mcp"


def _page_query(
    status_filter: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
) -> "firestore.Query":
    """Build the filtered, ``(date DESC, id ASC)`` query shared by page listing and counting."""
    query = db.collection(COLLECTION)
    if status_filter and status_filter in VALID_STATUSES:
        query = query.where(filter=FieldFilter("status", "==", status_filter))
    if date_from:
        query = query.where(filter=FieldFilter("date", ">=", date_from))
    if date_to:
        query = query.where(filter=FieldFilter("date", "<=", date_to))
    return query.order_by(
        "date", direction=firestore.Query.DESCENDING
    ).order_by("id")


def count_invoices_page(
    status_filter: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
) -> Optional[int]:
    """Return total matching rows or ``None`` on error (reuses page query/``order_by`` index)."""
    try:
        values = _aggregation_values(
            _page_query(status_filter, date_from, date_to).count(alias="n").get()
        )
        n = values.get("n")
        return int(n) if n is not None else None
    except Exception as exc:
        logger.warning("count_invoices_page: aggregation failed: %s", exc)
        return None


def list_invoices_page(
    status_filter: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    limit: int = PAGE_SIZE,
    cursor: Optional[str] = None,
    offset: int = 0,
) -> tuple[list[dict], Optional[str]]:
    """Return ``(page_docs, next_cursor)`` ordered ``(date DESC, id ASC)``."""
    if offset and cursor:
        raise ValueError(
            "cursor et offset s'excluent \u2014 chacun nomme une position"
        )
    try:
        query = _page_query(status_filter, date_from, date_to)
        if offset:
            query = query.offset(offset)

        # Malformed cursor degrades to page 1.
        values = decode_cursor(cursor)
        if values and len(values) == 2:
            query = query.start_after({"date": values[0], "id": values[1]})

        docs = [doc.to_dict() for doc in query.limit(limit + 1).stream()]

        next_cursor = None
        if len(docs) > limit:
            docs = docs[:limit]
            last = docs[-1]
            next_cursor = encode_cursor([last.get("date"), last.get("id")])

        return docs, next_cursor
    except Exception as exc:
        logger.warning("list_invoices_page failed: %s", type(exc).__name__)
        return [], None


WRITE_OFF_KINDS = ("radiation", "contre_passation")
_RADIATION, _CONTRE_PASSATION = WRITE_OFF_KINDS

_WRITE_OFF_FIGURES = ("amount", "gst_amount", "qst_amount", "tax_claimed")
WRITE_OFF_REASON_MAX_LENGTH = 500

#: Linear credit-note format ``AAAA-NC###`` (CWE-1333).
CREDIT_NOTE_NUMBER_RE = re.compile(r"[0-9]{4}-NC[0-9]{3,}")


class WriteOffsUnreadable(ValueError):
    """Raised when ``write_offs`` violates the door schema (French message omits stored amounts)."""


INTEREST_EVENT_KINDS = ("avis_interets", "contre_passation")
_AVIS_INTERETS, _INTEREST_CONTRE_PASSATION = INTEREST_EVENT_KINDS
INTEREST_NOTICE_PREFIX = "AI"
INTEREST_NOTICE_COUNTER_PREFIX = "avis-interets-"
INTEREST_NOTICE_NUMBER_RE = re.compile(r"[0-9]{4}-AI[0-9]{3,}")
INTEREST_MAX_RATE_BPS = 10000


class InterestChargesUnreadable(ValueError):
    """The stored ``interest_charges`` is not the shape its two doors write."""


def _is_cents(value: object, *, positive: bool = False) -> bool:
    """*value* is integer cents — never a bool, a float or a text — ``> 0``
    when *positive*, ``>= 0`` otherwise."""
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    return value > 0 if positive else value >= 0


def _utc_midnight_day(value: object) -> Optional[date]:
    """Return calendar ``date`` for a tz-aware UTC midnight ``datetime``, else ``None`` (Rule 5)."""
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    at = value.astimezone(timezone.utc)
    if (at.hour, at.minute, at.second, at.microsecond) != (0, 0, 0, 0):
        return None
    return at.date()


def write_off_events(invoice: dict) -> list[dict]:
    """Validate and return ``invoice['write_offs']`` in append order (raises :class:`WriteOffsUnreadable` if malformed)."""
    events = invoice.get("write_offs", [])
    if not isinstance(events, list):
        raise WriteOffsUnreadable("les radiations ne sont pas une liste")
    seen: set[str] = set()
    numbers: set[str] = set()
    radiations: dict[str, tuple[date, dict]] = {}
    cancelled: set[str] = set()
    for position, event in enumerate(events, start=1):
        where = f"événement n° {position}"
        if not isinstance(event, dict):
            raise WriteOffsUnreadable(f"{where} : ce n'est pas un enregistrement")
        event_id = event.get("id")
        if not isinstance(event_id, str) or not event_id.strip():
            raise WriteOffsUnreadable(f"{where} : identifiant absent")
        if event_id in seen:
            raise WriteOffsUnreadable(f"{where} : identifiant en double")
        seen.add(event_id)
        kind = event.get("kind")
        if kind not in WRITE_OFF_KINDS:
            raise WriteOffsUnreadable(f"{where} : nature inconnue")
        day = _utc_midnight_day(event.get("date"))
        if day is None:
            raise WriteOffsUnreadable(
                f"{where} : date illisible (un jour, à minuit UTC)")
        if not _is_cents(event.get("amount"), positive=True):
            raise WriteOffsUnreadable(
                f"{where} : montant illisible (des cents entiers, positifs)")
        if not (_is_cents(event.get("gst_amount"))
                and _is_cents(event.get("qst_amount"))):
            raise WriteOffsUnreadable(
                f"{where} : TPS ou TVQ illisible (des cents entiers)")
        if event["gst_amount"] + event["qst_amount"] > event["amount"]:
            raise WriteOffsUnreadable(f"{where} : la TPS et la TVQ dépassent le montant")
        if not isinstance(event.get("tax_claimed"), bool):
            raise WriteOffsUnreadable(f"{where} : réclamation des taxes illisible")
        if not event["tax_claimed"] and (event["gst_amount"] or event["qst_amount"]):
            raise WriteOffsUnreadable(
                f"{where} : taxes non réclamées, mais une part de TPS ou de "
                "TVQ inscrite")
        reverses = event.get("reverses_id")
        if not isinstance(reverses, str):
            raise WriteOffsUnreadable(f"{where} : lien de contre-passation illisible")
        if kind == _RADIATION:
            if reverses:
                raise WriteOffsUnreadable(f"{where} : une radiation ne contre-passe rien")
            number = event.get("credit_note_number")
            if not (isinstance(number, str)
                    and CREDIT_NOTE_NUMBER_RE.fullmatch(number)):
                raise WriteOffsUnreadable(
                    f"{where} : numéro de note de crédit illisible (AAAA-NC###)")
            if number[:4] != f"{day.year:04d}":
                raise WriteOffsUnreadable(
                    f"{where} : numéro de note de crédit d'une autre année que "
                    "la radiation")
            if number in numbers:
                raise WriteOffsUnreadable(
                    f"{where} : numéro de note de crédit en double")
            numbers.add(number)
            radiations[event_id] = (day, event)
            continue
        if "credit_note_number" in event:
            raise WriteOffsUnreadable(
                f"{where} : une contre-passation ne porte aucun numéro de note "
                "de crédit")
        original = radiations.get(reverses)
        if original is None:
            raise WriteOffsUnreadable(
                f"{where} : contre-passation d'aucune radiation antérieure de "
                "la facture")
        if reverses in cancelled:
            raise WriteOffsUnreadable(f"{where} : radiation déjà contre-passée")
        radiation_day, radiation = original
        if any(event[name] != radiation[name] for name in _WRITE_OFF_FIGURES):
            raise WriteOffsUnreadable(
                f"{where} : contre-passation dont les montants diffèrent de la "
                "radiation")
        if day < radiation_day:
            raise WriteOffsUnreadable(
                f"{where} : contre-passation antérieure à sa radiation")
        cancelled.add(reverses)
    return list(events)


def standing_write_offs(invoice: dict) -> list[dict]:
    """The radiations of *invoice* that STAND — no contre_passation names
    them — in stored order. PURE; raises :class:`WriteOffsUnreadable` on a
    malformed array (:func:`write_off_events`)."""
    events = write_off_events(invoice)
    cancelled = {e["reverses_id"] for e in events if e["kind"] == _CONTRE_PASSATION}
    return [e for e in events
            if e["kind"] == _RADIATION and e["id"] not in cancelled]


def written_off_of(invoice: dict) -> int:
    """What stands written off *invoice*, in cents, taxes included: the sum
    of its standing radiations (:func:`standing_write_offs`). DERIVED, never
    stored. PURE; RAISES on a malformed array — a bad event never counts
    as 0."""
    return sum(e["amount"] for e in standing_write_offs(invoice))


def interest_charge_events(invoice: dict) -> list[dict]:
    """The overdue-interest notice events of *invoice*, in stored append order.

    VALIDATED: ``[]`` when absent, :class:`InterestChargesUnreadable` when the
    array or any element violates the door contract. PURE."""
    events = invoice.get("interest_charges", [])
    if not isinstance(events, list):
        raise InterestChargesUnreadable("les avis d'intérêts ne sont pas une liste")
    seen: set[str] = set()
    numbers: set[str] = set()
    notices: dict[str, tuple[date, dict]] = {}
    cancelled: set[str] = set()
    for position, event in enumerate(events, start=1):
        where = f"avis d'intérêts n° {position}"
        if not isinstance(event, dict):
            raise InterestChargesUnreadable(f"{where} : ce n'est pas un enregistrement")
        event_id = event.get("id")
        if not isinstance(event_id, str) or not event_id.strip():
            raise InterestChargesUnreadable(f"{where} : identifiant absent")
        if event_id in seen:
            raise InterestChargesUnreadable(f"{where} : identifiant en double")
        seen.add(event_id)
        kind = event.get("kind")
        if kind not in INTEREST_EVENT_KINDS:
            raise InterestChargesUnreadable(f"{where} : nature inconnue")
        day = _utc_midnight_day(event.get("date"))
        if day is None:
            raise InterestChargesUnreadable(
                f"{where} : date illisible (un jour, à minuit UTC)")
        if not _is_cents(event.get("amount"), positive=True):
            raise InterestChargesUnreadable(
                f"{where} : montant illisible (des cents entiers, positifs)")
        reverses = event.get("reverses_id")
        if not isinstance(reverses, str):
            raise InterestChargesUnreadable(f"{where} : lien de contre-passation illisible")
        if kind == _AVIS_INTERETS:
            if reverses:
                raise InterestChargesUnreadable(
                    f"{where} : un avis d'intérêts ne contre-passe rien")
            p_start = _utc_midnight_day(event.get("period_start"))
            p_end = _utc_midnight_day(event.get("period_end"))
            if p_start is None or p_end is None or p_start >= p_end or p_end > day:
                raise InterestChargesUnreadable(
                    f"{where} : période d'intérêts illisible ou incohérente")
            if not _is_cents(event.get("principal"), positive=True):
                raise InterestChargesUnreadable(
                    f"{where} : capital illisible (des cents entiers, positifs)")
            rate_bps = event.get("rate_bps")
            if (not isinstance(rate_bps, int) or isinstance(rate_bps, bool)
                    or rate_bps <= 0 or rate_bps > INTEREST_MAX_RATE_BPS):
                raise InterestChargesUnreadable(
                    f"{where} : taux annuel en points de base illisible")
            days = event.get("days")
            if (not isinstance(days, int) or isinstance(days, bool)
                    or days <= 0 or days != (p_end - p_start).days):
                raise InterestChargesUnreadable(
                    f"{where} : nombre de jours illisible ou incohérent avec la période")
            number = event.get("interest_notice_number")
            if not (isinstance(number, str)
                    and INTEREST_NOTICE_NUMBER_RE.fullmatch(number)):
                raise InterestChargesUnreadable(
                    f"{where} : numéro d'avis d'intérêts illisible (AAAA-AI###)")
            if number[:4] != f"{day.year:04d}":
                raise InterestChargesUnreadable(
                    f"{where} : numéro d'avis d'intérêts d'une autre année que l'avis")
            if number in numbers:
                raise InterestChargesUnreadable(
                    f"{where} : numéro d'avis d'intérêts en double")
            numbers.add(number)
            notices[event_id] = (day, event)
            continue
        if "interest_notice_number" in event:
            raise InterestChargesUnreadable(
                f"{where} : une contre-passation ne porte aucun numéro d'avis d'intérêts")
        original = notices.get(reverses)
        if original is None:
            raise InterestChargesUnreadable(
                f"{where} : contre-passation d'aucun avis d'intérêts antérieur")
        if reverses in cancelled:
            raise InterestChargesUnreadable(f"{where} : avis d'intérêts déjà contre-passé")
        orig_day, orig_event = original
        if event["amount"] != orig_event["amount"]:
            raise InterestChargesUnreadable(
                f"{where} : contre-passation dont le montant diffère de l'avis d'intérêts")
        if day < orig_day:
            raise InterestChargesUnreadable(
                f"{where} : contre-passation antérieure à son avis d'intérêts")
        cancelled.add(reverses)
    return list(events)


def standing_interest_charges(invoice: dict) -> list[dict]:
    """The ``avis_interets`` events of *invoice* that STAND (not cancelled)."""
    events = interest_charge_events(invoice)
    cancelled = {
        e["reverses_id"] for e in events if e["kind"] == _INTEREST_CONTRE_PASSATION
    }
    return [e for e in events
            if e["kind"] == _AVIS_INTERETS and e["id"] not in cancelled]


def interest_charged_of(invoice: dict) -> int:
    """Total standing overdue interest charged on *invoice* (cents, TPS/TVQ exempt)."""
    return sum(e["amount"] for e in standing_interest_charges(invoice))


def principal_and_interest_paid(
    invoice: dict,
    admin_rows: Optional[list[dict]] = None,
) -> tuple[int, int]:
    """Impute *invoice*'s ``amount_paid`` per art. 1571 C.c.Q.: interest first,
    then invoiced principal. Returns ``(principal_paid, interest_paid)``.

    When *admin_rows* (the invoice's ledger receipts) is supplied and matches
    ``amount_paid``, imputation runs chronologically so a subsequent
    ``avis_interets`` never retroactively shifts capital extinguished by an
    earlier payment back into unpaid principal. PURE."""
    paid = _stored_cents(invoice, "amount_paid")
    interest = interest_charged_of(invoice)
    if admin_rows is not None and paid > 0:
        standing_payments = [
            r for r in admin_rows if _standing_admin_encaissement(r)
        ]
        if (all(_is_cents(r.get("amount")) for r in standing_payments)
                and sum(int(r["amount"]) for r in standing_payments) == paid):
            events: list[tuple[date, int, int, int, str]] = []
            for idx, ev in enumerate(standing_interest_charges(invoice)):
                day = (_utc_midnight_day(ev.get("date"))
                       or _utc_midnight_day(ev.get("period_end"))
                       or date.min)
                events.append((day, 0, idx, int(ev["amount"]), "notice"))
            for idx, tx in enumerate(standing_payments):
                day = _due_day_of({"due_date": tx.get("date")}) or date.min
                seq = int(tx.get("sequence") or idx)
                events.append((day, 1, seq, int(tx["amount"]), "payment"))
            events.sort(key=lambda item: (item[0], item[1], item[2]))
            unpaid_interest = 0
            principal_paid = 0
            interest_paid = 0
            for _, _, _, amt, kind in events:
                if kind == "notice":
                    unpaid_interest += amt
                else:
                    to_interest = min(amt, unpaid_interest)
                    unpaid_interest -= to_interest
                    interest_paid += to_interest
                    principal_paid += amt - to_interest
            return principal_paid, interest_paid
    interest_paid = min(max(0, paid), interest)
    return paid - interest_paid, interest_paid


def unpaid_principal_of(
    invoice: dict,
    admin_rows: Optional[list[dict]] = None,
) -> int:
    """Unpaid invoiced principal (``amount_due`` net of principal paid and
    standing write-offs, excluding overdue interest). Simple interest and
    bad-debt TPS/TVQ relief accrue on this principal alone."""
    due = _stored_cents(invoice, "amount_due")
    written = written_off_of(invoice)
    principal_paid, _ = principal_and_interest_paid(invoice, admin_rows)
    return max(0, due - principal_paid - written)


def _due_day_of(invoice: dict) -> Optional[date]:
    """Calendar date of *invoice*'s ``due_date``, or ``None`` if absent/unreadable."""
    raw = invoice.get("due_date")
    if isinstance(raw, datetime):
        return (raw.astimezone(timezone.utc) if raw.tzinfo else raw).date()
    if isinstance(raw, date):
        return raw
    return None


def interest_period_start(invoice: dict) -> Optional[date]:
    """Start day for the next ``avis_interets`` on *invoice*: latest standing
    notice's ``period_end`` if one stands, else *invoice*'s ``due_date``."""
    standing = standing_interest_charges(invoice)
    if standing:
        return _utc_midnight_day(standing[-1].get("period_end"))
    return _due_day_of(invoice)


def compute_simple_interest(principal_cents: int, rate_bps: int, days: int) -> int:
    """Simple annual interest: ``round_half_up(principal × rate_bps × days / (10000 × 365))``.
    Exempt from TPS/TVQ; never compounded."""
    if principal_cents <= 0 or rate_bps <= 0 or days <= 0:
        return 0
    raw = (
        Decimal(principal_cents)
        * Decimal(rate_bps)
        * Decimal(days)
        / (Decimal(10000) * Decimal(365))
    )
    return int(raw.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


class UnreadableAmount(ValueError):
    """Raised when a stored amount cannot parse as integer cents.

    Message is the field name alone (raised outside the failed ``int()`` call
    so stored amounts are never chained or quoted in tracebacks/logs).
    """


def _stored_cents(invoice: dict, field: str) -> int:
    """``int()`` of *invoice*'s stored *field* — an absent one as 0, as
    :func:`balance_of` always read it — or :class:`UnreadableAmount` naming
    *field*, never the value."""
    value = invoice.get(field, 0)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        pass
    raise UnreadableAmount(field)


def balance_of(invoice: dict) -> int:
    """Return derived live balance in cents: ``amount_due + interest_charged - amount_paid - written_off``.

    ``amount_due`` is frozen at issuance; raises :class:`UnreadableAmount`,
    :class:`WriteOffsUnreadable`, or :class:`InterestChargesUnreadable` on invalid data.
    """
    return (_stored_cents(invoice, "amount_due")
            - _stored_cents(invoice, "amount_paid")
            - written_off_of(invoice)
            + interest_charged_of(invoice))


#: Fields inspected by :func:`balance_of`, in evaluation order.
_BALANCE_FIELDS = ("amount_due", "amount_paid", "write_offs", "interest_charges")


def _write_offs_unreadable(invoice: dict) -> bool:
    """True when :func:`written_off_of` cannot read *invoice*'s array."""
    try:
        written_off_of(invoice)
    except WriteOffsUnreadable:
        return True
    return False


def _interest_charges_unreadable(invoice: dict) -> bool:
    """True when :func:`interest_charged_of` cannot read *invoice*'s array."""
    try:
        interest_charged_of(invoice)
    except InterestChargesUnreadable:
        return True
    return False


def unreadable_balance_field(invoice: dict) -> Optional[str]:
    """Return the first unreadable field name in ``_BALANCE_FIELDS`` order, or ``None``.

    Allows callers to name the bad field without quoting stored amounts in logs.
    """
    for name in _BALANCE_FIELDS:
        if name == "write_offs":
            if _write_offs_unreadable(invoice):
                return name
            continue
        if name == "interest_charges":
            if _interest_charges_unreadable(invoice):
                return name
            continue
        try:
            int(invoice.get(name, 0))
        except (TypeError, ValueError, OverflowError):
            return name
    return None


#: How a refusal names each field :func:`unreadable_balance_field` can
#: return — the opening of its French sentence, never the stored value.
_UNREADABLE_OPENINGS = {
    "amount_due": "Le montant dû enregistré sur {where} est illisible",
    "amount_paid": "Le montant payé enregistré sur {where} est illisible",
    "write_offs": "Les radiations enregistrées sur {where} sont illisibles",
    "interest_charges": "Les avis d'intérêts enregistrés sur {where} sont illisibles",
}


def unreadable_transition_field(invoice: dict) -> Optional[str]:
    """Return the first field name that blocks :func:`available_transitions`, or ``None``.

    Issued invoices check full balance; non-issued check ``amount_paid`` leniency
    plus ``write_offs`` / ``interest_charges`` when ``status == 'payée'``.
    """
    status = invoice.get("status", "")
    if status in _ISSUED_STATUSES:
        return unreadable_balance_field(invoice)
    try:
        _payment_recorded(invoice)
    except (TypeError, ValueError, OverflowError):
        return "amount_paid"
    if status == "payée":
        if _write_offs_unreadable(invoice):
            return "write_offs"
        if _interest_charges_unreadable(invoice):
            return "interest_charges"
    return None


def payments_print_defect(invoice: dict, standing_receipts: list[dict]) -> Optional[str]:
    """Return print-blocking defect code (``payments_mismatch`` or ``paid_by_hand``), or ``None``.

    Refuses printing a note d'honoraires when standing receipts do not sum to
    ``amount_paid`` or when a manually set ``payée`` status leaves a non-zero
    balance; invoices settled to zero by standing write-offs remain printable.
    """
    paid = _stored_cents(invoice, "amount_paid") if invoice.get("amount_paid") else 0
    if sum(int(r.get("amount", 0) or 0) for r in standing_receipts) != paid:
        return "payments_mismatch"
    if invoice.get("status") == "payée" and balance_of(invoice) > 0:
        return "paid_by_hand"
    return None


def _settled_status(
    invoice: dict, *, paid: int, written_off: int, carries_write_off: bool,
) -> Optional[str]:
    """Compute status after a payment or write-off change, or ``None`` if unchanged.

    Flips issued invoices to ``payée`` when ``paid + written_off >= amount_due + interest``;
    reopens settled ``payée`` invoices when falling short (to ``en_retard`` if carrying a
    write-off or interest charge, else ``envoyée``), leaving manual ``payée`` untouched.
    """
    status = invoice.get("status", "")
    recorded_before = (int(invoice.get("amount_paid", 0)) > 0
                       or written_off_of(invoice) > 0)
    total_due = int(invoice.get("amount_due", 0)) + interest_charged_of(invoice)
    if paid + written_off >= total_due:
        return "payée" if status in _ISSUED_STATUSES else None
    if status == "payée" and recorded_before:
        carries_late = carries_write_off or bool(interest_charge_events(invoice))
        return "en_retard" if carries_late else "envoyée"
    return None


class PaymentRefused(Exception):
    """A payment the invoice cannot take — raised by :func:`payment_updates`.

    Inside :func:`record_payment`'s transaction it aborts it (nothing is
    written); inside a caller's own ledger transaction it must abort THAT
    transaction too — never be caught and the ledger entry committed without
    its payment. The message is French and user-facing.
    """


def payment_updates(
    invoice: dict,
    new_amount_paid: int,
    paid_date,
    *,
    now: datetime,
    reducing: bool = False,
) -> dict:
    """Compute partial ``update()`` fields for an invoice payment change; raises :class:`PaymentRefused`.

    Pure calculation shared by :func:`record_payment` and ledger transactions so
    receipts and invoice settlement commit atomically. Caps against owed balance
    (``amount_due + interest - written_off``, never ``total``), allows reductions
    on voided invoices, settles/reopens via :func:`_settled_status`, and clears
    ``paid_date`` when ``new_amount_paid == 0``.
    """
    if not isinstance(new_amount_paid, int) or isinstance(new_amount_paid, bool):
        raise PaymentRefused("Le montant encaissé doit être un nombre entier de cents.")
    amount = new_amount_paid
    if amount < 0:
        raise PaymentRefused("Le montant encaissé ne peut pas être négatif.")

    status = invoice.get("status", "")
    if status == "annulée" and not reducing:
        raise PaymentRefused(
            "Cette facture est annulée : aucun encaissement ne peut y "
            "être porté."
        )
    if status == "brouillon":
        raise PaymentRefused(
            "Cette facture est encore un brouillon : envoyez-la avant "
            "d'y porter un encaissement."
        )
    if reducing and amount > int(invoice.get("amount_paid", 0)):
        raise PaymentRefused(
            "Une réduction d'encaissement ne peut pas dépasser le montant "
            "déjà encaissé sur la facture."
        )

    # Cap against owed balance (amount_due + interest - written_off), never `total`
    # when a retainer was applied, so a payment never produces a negative balance.
    written_off = written_off_of(invoice)
    interest = interest_charged_of(invoice)
    cap = int(invoice.get("amount_due", 0)) + interest - written_off
    if amount > cap:
        raise PaymentRefused(
            "Le montant encaissé ne peut pas dépasser le solde dû "
            f"({cap / 100:.2f} $). Pour un trop-perçu, portez-le au "
            "fidéicommis plutôt qu'à la facture."
        )

    updates: dict = {
        "amount_paid": amount,
        "paid_date": paid_date if amount > 0 else None,
        **provenance.update_fields(now),
    }

    settled = _settled_status(
        invoice, paid=amount, written_off=written_off,
        carries_write_off=bool(write_off_events(invoice)))
    if settled is not None:
        updates["status"] = settled
    return updates


def get_invoices_by_number(number: str) -> list[dict]:
    """Fetch all invoices matching *number* strictly (raises on error; authoritative ``id``)."""
    wanted = (number or "").strip()
    if not wanted:
        return []
    return [
        {**(snap.to_dict() or {}), "id": snap.id}
        for snap in db.collection(COLLECTION)
        .where(filter=FieldFilter("invoice_number", "==", wanted))
        .stream()
    ]


def record_payment(
    invoice_id: str,
    amount_paid: int,
    paid_date: Optional[datetime] = None,
) -> tuple[Optional[dict], list[str]]:
    """Record or clear ``amount_paid`` inside one transaction via :func:`payment_updates`.

    Flips issued invoices to ``payée`` at zero balance and reopens payment-settled
    ``payée`` invoices (leaving manually set ``payée`` untouched). Fails closed
    on read errors; ledger writes invoke :func:`payment_updates` directly inside
    their own transaction.
    """
    errors: list[str] = []
    try:
        amount = int(amount_paid)
    except (TypeError, ValueError):
        return None, ["Le montant encaissé doit être un nombre entier de cents."]
    if amount < 0:
        return None, ["Le montant encaissé ne peut pas être négatif."]

    ref = db.collection(COLLECTION).document(invoice_id)

    @firestore.transactional
    def _apply(transaction) -> dict:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise PaymentRefused("Facture introuvable.")
        invoice = snap.to_dict() or {}
        updates = payment_updates(
            invoice, amount, paid_date, now=datetime.now(timezone.utc)
        )
        transaction.update(ref, updates)
        return {**invoice, **updates}

    try:
        return _apply(db.transaction()), errors
    except PaymentRefused as refusal:
        return None, [str(refusal)]
    except Exception:
        log_unexpected("invoice operation failed")
        return None, ["Erreur. Veuillez réessayer."]


#: Refusal message when attempting to void via status update (void_invoice releases sources).
VOID_BY_STATUS_REFUSED = (
    "Une facture ne s'annule pas par un changement de statut : utilisez "
    "« Annuler » sur la fiche de la facture — c'est la seule voie qui libère "
    "ses entrées de temps et ses déboursés."
)


def update_status(
    invoice_id: str,
    new_status: str,
    *,
    expected_etag: Optional[str] = None,
) -> tuple[bool, str]:
    """Transition an invoice to *new_status* with cause ``manuel``; returns ``(success, error)``."""
    _doc, errors = update_status_report(
        invoice_id, new_status, expected_etag=expected_etag)
    if errors:
        return False, errors[0]
    return True, ""


#: Status change causes logged to ``invoice_status_changed`` (``echeance`` is cron-only).
STATUS_CAUSES = ("manuel", "echeance")

#: Generic error returned by :func:`update_status_report` when transaction commit raises.
STATUS_UPDATE_FAILED = "Erreur. Veuillez réessayer."


def _lateness_refusal(invoice: dict, new_status: str) -> Optional[_StatusRefused]:
    """Return refusal naming the prorogued overdue start day when lateness forbids the move."""
    current = invoice.get("status", "")
    first = first_overdue_day(invoice)
    if current == "envoyée" and new_status == "en_retard":
        if first is None:
            return _StatusRefused(
                "Cette facture n'a pas de date d'échéance : elle ne peut pas "
                "être « en retard ».", "pas_en_retard")
        if balance_of(invoice) <= 0:
            return _StatusRefused(
                "Cette facture n'a plus de solde dû : elle ne peut pas être "
                "« en retard ».", "pas_en_retard")
        return _StatusRefused(
            "L'échéance de cette facture n'est pas passée : elle sera en "
            f"retard à compter du {first.isoformat()} (une échéance qui tombe "
            "un samedi, un dimanche ou un jour férié est reportée au jour "
            "ouvrable suivant).", "pas_en_retard")
    if current == "en_retard" and new_status == "envoyée" and first is not None:
        return _StatusRefused(
            f"Cette facture est en retard depuis le {first.isoformat()} : le "
            "retard suit l'échéance et ne se retire pas. « Retirer le retard » "
            "ne corrige qu'un retard marqué avant l'échéance.", "retard_avere")
    return None


#: French labels matching ``_BALANCE_FIELDS`` for ``montant_illisible`` refusals (no stored values).
BALANCE_FIELD_LABELS = {"amount_due": "montant dû", "amount_paid": "montant payé",
                        "write_offs": "radiations", "interest_charges": "avis d'intérêts"}


def unreadable_amount_message(field: str, consequence: str, *,
                              number: str = "") -> str:
    """Format a PII-free ``montant_illisible`` French error naming *field* and *consequence*."""
    where = f"la facture {number}" if number else "cette facture"
    opening = _UNREADABLE_OPENINGS.get(
        field, f"Le {field} enregistré sur {{where}} est illisible")
    return (f"{opening.format(where=where)} : {consequence}. La facture "
            "doit d'abord être réparée.")


def update_status_report(
    invoice_id: str,
    new_status: str,
    *,
    expected_etag: Optional[str] = None,
    cause: str = "manuel",
) -> tuple[Optional[dict], list[str]]:
    """Transition an invoice status transactionally; returns ``(written_invoice, errors)``.

    Refuses ``annulée`` immediately (use :func:`void_invoice`), enforces
    ``expected_etag``, validates readable balance before entering issued statuses,
    and checks :func:`available_transitions` against ``today_mtl()``.
    """
    if cause not in STATUS_CAUSES:
        raise ValueError(f"cause inconnue : {cause!r}")
    if cause == "echeance" and new_status != "en_retard":
        raise ValueError("l'échéance ne cause que le passage à « en_retard »")
    if new_status == "annulée":
        log_invoice_event("invoice_refused", invoice_id, outcome="refused",
                          operation="status", reason="annulation_par_statut")
        return None, [VOID_BY_STATUS_REFUSED]

    ref = db.collection(COLLECTION).document(invoice_id)

    @firestore.transactional
    def _apply(transaction) -> tuple[str, dict]:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _StatusRefused("Facture introuvable.", "introuvable")
        invoice = snap.to_dict() or {}
        if not concurrency.matches(invoice, expected_etag):
            raise concurrency.StaleWrite()

        current = invoice.get("status", "")
        # Refuse unreadable transition/balance fields by name before int() tracebacks can quote them.
        unreadable = unreadable_transition_field(invoice)
        if unreadable is not None:
            judged = ("son retard" if current in _ISSUED_STATUSES
                      else "son changement de statut")
            raise _StatusRefused(unreadable_amount_message(
                unreadable,
                f"{judged} ne peut pas être jugé, et rien n'a été écrit"),
                "montant_illisible")
        # Refuse moving into an issued status if balance_of would later fail.
        if current not in _ISSUED_STATUSES and new_status in _ISSUED_STATUSES:
            unissuable = unreadable_balance_field(invoice)
            if unissuable is not None:
                once = ("une fois envoyée" if current == "brouillon"
                        else "une fois rouverte")
                raise _StatusRefused(unreadable_amount_message(
                    unissuable,
                    f"{once}, son solde ne pourrait jamais être "
                    "jugé, et rien n'a été écrit"),
                    "montant_illisible")
        if new_status not in available_transitions(invoice, today=today_mtl()):
            # Name the proper reversal door when a write-off or ledger receipt blocks reopening.
            if (current == "payée" and new_status == "envoyée"
                    and standing_write_offs(invoice)):
                raise _StatusRefused(
                    "Cette facture est soldée par une radiation : « Annuler "
                    "la radiation », sur sa fiche, la rouvrira d'elle-même.",
                    "radiation_inscrite")
            if current == "payée" and new_status == "envoyée":
                raise _StatusRefused(
                    "Cette facture porte un encaissement inscrit au grand livre. "
                    "Contre-passez l'écriture dans « Administration » — la facture "
                    "rouvrira d'elle-même."
                )
            if new_status == "payée":
                raise _StatusRefused(
                    "Une facture se marque payée par un encaissement inscrit au "
                    "registre d'administration, jamais à la main."
                )
            lateness = _lateness_refusal(invoice, new_status)
            if lateness is not None:
                raise lateness
            raise _StatusRefused(
                f"Transition de « {STATUS_LABELS.get(current, current)} » vers "
                f"« {STATUS_LABELS.get(new_status, new_status)} » non permise."
            )

        updates = {
            "status": new_status,
            **provenance.update_fields(datetime.now(timezone.utc)),
        }
        transaction.update(ref, updates)
        return current, {**invoice, **updates}

    try:
        previous, written = _apply(db.transaction())
    except concurrency.StaleWrite:
        log_invoice_event("invoice_refused", invoice_id, outcome="refused",
                          operation="status", reason="stale_etag")
        return None, [concurrency.STALE_ETAG_ERROR]
    except _StatusRefused as refusal:
        log_invoice_event("invoice_refused", invoice_id, outcome="refused",
                          operation="status", reason=refusal.reason)
        return None, [str(refusal)]
    except Exception:
        log_unexpected("invoice status update failed", invoice_id=invoice_id)
        return None, [STATUS_UPDATE_FAILED]
    provenance.note_commit(COLLECTION, invoice_id)
    log_invoice_event("invoice_status_changed", invoice_id,
                      from_status=previous, to_status=new_status,
                      cause=cause, via=written.get("updated_via", ""))
    return written, []


#: Refused beyond ceiling rather than truncated via sanitize.
VOID_REASON_MAX_LENGTH = 500


def invalid_void_reason(reason: object) -> list[str]:
    """Validate void *reason* without truncating or stripping markup (``''`` allowed)."""
    if not isinstance(reason, str):
        return ["Le motif de l'annulation doit être un texte."]
    if len(reason) > VOID_REASON_MAX_LENGTH:
        return [
            f"Le motif de l'annulation dépasse {VOID_REASON_MAX_LENGTH} "
            f"caractères ({len(reason)}) : il n'est jamais tronqué — "
            "raccourcissez-le."
        ]
    if sanitize(reason, max_length=VOID_REASON_MAX_LENGTH) != reason:
        return [
            "Le motif de l'annulation contient un passage entre chevrons "
            "(< … >) qui serait supprimé à l'enregistrement : retirez les "
            "chevrons."
        ]
    return []


def void_invoice_report(
    invoice_id: str,
    *,
    expected_etag: Optional[str] = None,
    reason: str = "",
) -> tuple[Optional[dict], list[str]]:
    """Void an invoice (``annulée``) and release its source entries in one transaction.

    Validates *reason* first (refused rather than truncated), refuses if standing
    write-offs, interest notices, recorded payments, or ledger receipts exist, or
    if line items are missing under a non-zero subtotal. Reports foreign-reassigned
    and missing sources without blocking cancellation.
    """
    from models.time_entry import COLLECTION as TE_COLLECTION
    from models.expense import COLLECTION as EXP_COLLECTION

    reason_errors = invalid_void_reason(reason)
    if reason_errors:
        log_invoice_event("invoice_refused", invoice_id, outcome="refused",
                          operation="void", reason="motif_invalide")
        return None, reason_errors
    reason = reason.strip()

    invoice_ref = db.collection(COLLECTION).document(invoice_id)

    @firestore.transactional
    def _apply(transaction) -> dict:
        snap = invoice_ref.get(transaction=transaction)
        if not snap.exists:
            raise _VoidRefused("Facture introuvable.", "introuvable")
        invoice = snap.to_dict() or {}

        status = invoice.get("status", "")
        if status == "annulée":
            raise _VoidRefused("Cette facture est déjà annulée.", "deja_annulee")
        # Standing radiation must be reversed via its own door before voiding.
        try:
            radiated = bool(standing_write_offs(invoice))
        except WriteOffsUnreadable:
            raise _VoidRefused(
                unreadable_amount_message(
                    "write_offs",
                    "l'annulation ne peut pas être jugée, et rien n'a été "
                    "annulé"),
                "radiations_illisibles",
            ) from None
        if radiated:
            raise _VoidRefused(
                "Une radiation est inscrite sur cette facture : annulez-la "
                "d'abord (« Annuler la radiation », sur sa fiche), puis "
                "annulez la facture. Rien n'a été annulé.",
                "radiation_inscrite",
            )
        try:
            standing_interest = standing_interest_charges(invoice)
        except InterestChargesUnreadable:
            raise _VoidRefused(
                unreadable_amount_message(
                    "interest_charges",
                    "l'annulation ne peut pas être jugée, et rien n'a été "
                    "annulé"),
                "interets_illisibles",
            ) from None
        if standing_interest:
            raise _VoidRefused(
                "Un avis d'intérêts est inscrit sur cette facture : annulez-le "
                "d'abord (« Annuler l'avis d'intérêts », sur sa fiche), puis "
                "annulez la facture. Rien n'a été annulé.",
                "avis_interets_inscrit",
            )
        if status == "payée":
            raise _VoidRefused(
                "Impossible d'annuler une facture déjà payée : contre-passez "
                "d'abord l'encaissement qui l'a soldée, ou rouvrez-la si le "
                "statut a été posé à la main.",
                "payee",
            )
        if not concurrency.matches(invoice, expected_etag):
            raise concurrency.StaleWrite()

        items = [
            d.to_dict() or {}
            for d in invoice_ref.collection(LINE_ITEMS_SUB).stream(
                transaction=transaction
            )
        ]
        admin_rows = [
            d.to_dict() or {}
            for d in db.collection(_ADMIN_TRANSACTIONS)
            .where(filter=FieldFilter("invoice_id", "==", invoice_id))
            .stream(transaction=transaction)
        ]
        trust_rows = [
            d.to_dict() or {}
            for d in db.collection(_TRUST_TRANSACTIONS)
            .where(filter=FieldFilter("invoice_id", "==", invoice_id))
            .stream(transaction=transaction)
        ]

        # Check trust register first: it is the source of truth for trust fee receipts.
        standing_admin = [r for r in admin_rows if _standing_admin_encaissement(r)]
        trust_linked = any(_standing_trust_fee_payment(r) for r in trust_rows) or any(
            r.get("trust_transaction_id") for r in standing_admin
        )
        if trust_linked:
            raise _VoidRefused(
                "Cette facture est acquittée, en tout ou en partie, par un "
                "paiement d'honoraires tiré du fidéicommis : contre-passez ce "
                "paiement dans « Fidéicommis » (la recette d'administration "
                "liée suit d'elle-même), puis annulez la facture. Rien n'a été "
                "annulé.",
                "paiement_fideicommis",
            )
        # Refuse unreadable stored amounts by field name before int() tracebacks quote values.
        unreadable = unreadable_transition_field(invoice)
        if unreadable is not None:
            raise _VoidRefused(unreadable_amount_message(
                unreadable,
                "son annulation ne peut pas être jugée, et rien n'a été "
                "annulé"),
                "montant_illisible")
        if _payment_recorded(invoice):
            raise _VoidRefused(
                f"Cette facture porte un encaissement de "
                f"{format_cents_fr(invoice.get('amount_paid', 0))} : "
                "contre-passez l'écriture "
                "dans « Administration », puis annulez la facture — sinon ses "
                "heures redeviendraient facturables alors que le paiement "
                "resterait sur une facture annulée. Rien n'a été annulé.",
                "paiement_inscrit",
            )
        if standing_admin:
            raise _VoidRefused(
                "Une écriture d'encaissement du registre d'administration est "
                "encore imputée sur cette facture : contre-passez-la dans "
                "« Administration », puis annulez la facture. Rien n'a été "
                "annulé.",
                "encaissement_administration",
            )

        if line_items_missing(invoice, items):
            raise _VoidRefused(
                "Les lignes de cette facture sont introuvables alors que son "
                "sous-total n'est pas nul : impossible de savoir quelles "
                "entrées libérer. Rien n'a été annulé.",
                "lignes_illisibles",
            )

        # Collect union of sources still pointing here and sources named by line items.
        sources: dict[tuple[str, str], Optional[dict]] = {}
        for col in (TE_COLLECTION, EXP_COLLECTION):
            for d in (
                db.collection(col)
                .where(filter=FieldFilter("invoice_id", "==", invoice_id))
                .stream(transaction=transaction)
            ):
                sources[(col, d.id)] = d.to_dict() or {}
        for item in items:
            source_id = item.get("source_id", "")
            if not source_id:
                continue  # adjustment line has no billing source
            col = TE_COLLECTION if item.get("type") == "fee" else EXP_COLLECTION
            if (col, source_id) in sources:
                continue
            source_snap = (
                db.collection(col).document(source_id).get(transaction=transaction)
            )
            sources[(col, source_id)] = (
                (source_snap.to_dict() or {}) if source_snap.exists else None
            )

        now = datetime.now(timezone.utc)
        report: dict = {
            "released_time_entry_ids": [],
            "released_expense_ids": [],
            "foreign_source_ids": [],
            "missing_source_ids": [],
        }
        releases = []
        for (col, source_id), data in sources.items():
            if data is None:
                report["missing_source_ids"].append(source_id)
                continue
            points_at = data.get("invoice_id") or ""
            if points_at and points_at != invoice_id:
                report["foreign_source_ids"].append(source_id)
                continue
            # Skip updating already-released rows so open edit forms do not lose their etag.
            if data.get("invoiced") or points_at:
                releases.append((col, source_id))
            key = (
                "released_time_entry_ids" if col == TE_COLLECTION
                else "released_expense_ids"
            )
            report[key].append(source_id)

        for col, source_id in releases:
            transaction.update(db.collection(col).document(source_id), {
                "invoiced": False,
                "invoice_id": None,
                **provenance.update_fields(now),
            })
        stamp = {
            "status": "annulée",
            "void_reason": reason,
            "voided_at": now,
            **provenance.update_fields(now),
        }
        transaction.update(invoice_ref, stamp)
        for key in report:
            report[key].sort()
        report["invoice"] = {**invoice, **stamp}
        return report

    try:
        report = _apply(db.transaction())
    except concurrency.StaleWrite:
        log_invoice_event("invoice_refused", invoice_id, outcome="refused",
                          operation="void", reason="stale_etag")
        return None, [concurrency.STALE_ETAG_ERROR]
    except _VoidRefused as refusal:
        log_invoice_event("invoice_refused", invoice_id, outcome="refused",
                          operation="void", reason=refusal.reason)
        return None, [str(refusal)]
    except Exception:
        log_unexpected("invoice void failed")
        return None, ["Erreur lors de l'annulation. Veuillez réessayer."]
    provenance.note_commit(COLLECTION, invoice_id)
    log_invoice_event(
        "invoice_voided", invoice_id,
        dossier_id=report["invoice"].get("dossier_id", ""),
        released_count=(
            len(report["released_time_entry_ids"])
            + len(report["released_expense_ids"])
        ),
        foreign_count=len(report["foreign_source_ids"]),
        missing_count=len(report["missing_source_ids"]),
    )
    return report, []


def void_invoice(
    invoice_id: str, *, expected_etag: Optional[str] = None,
) -> tuple[bool, str]:
    """Void an invoice via :func:`void_invoice_report` and return ``(success, error)``."""
    report, errors = void_invoice_report(invoice_id, expected_etag=expected_etag)
    if errors:
        return False, errors[0]
    return True, ""


SETTLED_BY_WRITE_OFF_LABEL = "Soldée par radiation"
PARTLY_PAID_WRITTEN_OFF_LABEL = "Payée en partie — solde radié"


def settlement_label(invoice: dict) -> str:
    """Return display status label, distinguishing write-off settlement on ``payée`` invoices."""
    status = invoice.get("status", "")
    if status != "payée":
        return STATUS_LABELS.get(status, status)
    if not standing_write_offs(invoice):
        return STATUS_LABELS["payée"]
    if _payment_recorded(invoice):
        return PARTLY_PAID_WRITTEN_OFF_LABEL
    return SETTLED_BY_WRITE_OFF_LABEL


def write_off_refusal(invoice: dict, *, today: date) -> str:
    """Return ``''`` when *invoice* is overdue and eligible for write-off on *today*, else French refusal."""
    if is_overdue(invoice, today=today):
        return ""
    status = invoice.get("status", "")
    if status == "brouillon":
        return ("Cette facture est encore un brouillon : seul le solde d'une "
                "facture en retard se radie.")
    if status == "annulée":
        return "Cette facture est annulée : il n'y a rien à radier."
    if status == "payée":
        return (f"Cette facture est « {settlement_label(invoice)} » : il n'y "
                "a plus de solde à radier.")
    if status not in _ISSUED_STATUSES:
        return "Seul le solde d'une facture en retard se radie."
    if balance_of(invoice) <= 0:
        return "Cette facture n'a plus de solde dû : il n'y a rien à radier."
    first = first_overdue_day(invoice)
    if first is None:
        return ("Cette facture n'a pas de date d'échéance : elle n'est jamais "
                "en retard, et son solde ne se radie pas.")
    return ("L'échéance de cette facture n'est pas passée : son solde ne se "
            f"radie qu'une fois la facture en retard, à compter du "
            f"{first.isoformat()} (une échéance qui tombe un samedi, un "
            "dimanche ou un jour férié est reportée au jour ouvrable "
            "suivant).")


def write_off_tax_parts(invoice: dict, amount: int) -> tuple[int, int]:
    """Compute proportional ``(gst, qst)`` in *amount* against *invoice* ``total`` (not ``amount_due``)."""
    if not _is_cents(amount):
        raise ValueError("amount : des cents entiers, positifs ou nuls")
    figures = {name: invoice.get(name)
               for name in ("total", "gst_amount", "qst_amount")}
    for name, value in figures.items():
        if not _is_cents(value):
            raise ValueError(f"{name} : des cents entiers, positifs ou nuls")
    total = figures["total"]
    if figures["gst_amount"] + figures["qst_amount"] > total:
        raise ValueError("gst_amount et qst_amount dépassent total")
    if total == 0:
        return 0, 0

    def _part(tax: int) -> int:
        return int((Decimal(amount) * Decimal(tax) / Decimal(total))
                   .quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    return _part(figures["gst_amount"]), _part(figures["qst_amount"])


#: Keys whose presence forbids one-shot repair scripts from rewriting payment fields directly.
REPAIR_REFUSED_KEYS = ("write_offs", "interest_charges")
_REPAIR_REFUSED_WHAT = {
    "write_offs": "une radiation",
    "interest_charges": "un avis d'intérêts",
}


def repair_script_refusal(invoice: dict) -> str:
    """Return ``''`` if a repair script may rewrite payments, else French refusal clause."""
    carried = [_REPAIR_REFUSED_WHAT[key] for key in REPAIR_REFUSED_KEYS
               if key in invoice and invoice[key] != []]
    if not carried:
        return ""
    return (f"porte {' et '.join(carried)} : un script de réparation ne "
            "réécrit jamais ses paiements")


class _WriteOffRefused(Exception):
    """Refusal raised inside a write-off transaction (aborts, never writes)."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class _WriteOffLanded(Exception):
    """Raised on transaction retry when this call's freshly minted write-off event already landed."""

    def __init__(self, invoice: dict) -> None:
        super().__init__("an earlier attempt of the write-off landed")
        self.invoice = invoice


#: Refusal when ``expected_etag`` is missing on a write-off or interest operation.
WRITE_OFF_VERSION_REQUIRED = (
    "La version de la facture est requise : rechargez sa fiche, puis "
    "recommencez. Rien n'a été écrit."
)

#: Returned when a write-off transaction raised and read-back confirms nothing wrote.
WRITE_OFF_NOT_WRITTEN = "La radiation a échoué : rien n'a été écrit. Veuillez réessayer."
WRITE_OFF_REVERSAL_NOT_WRITTEN = (
    "L'annulation de la radiation a échoué : rien n'a été écrit. Veuillez "
    "réessayer."
)

_DRIFT_ENCAISSEMENTS = (
    "Les encaissements inscrits au registre d'administration pour cette "
    "facture ne totalisent pas le montant payé qu'elle affiche : le registre "
    "et la facture ne concordent plus (contrôle d'intégrité n° 8). Rien n'a "
    "été radié — faites vérifier le compte d'administration avant de radier "
    "le solde."
)
_DRIFT_FIDEICOMMIS = (
    "Un paiement d'honoraires tiré du fidéicommis vise cette facture sans "
    "encaissement qui lui soit lié au registre d'administration : le "
    "fidéicommis, le registre et la facture ne concordent plus. Rien n'a été "
    "radié — faites vérifier les deux registres avant de radier le solde."
)


def _write_off_reason_text(reason: object, *, label: str) -> tuple[str, list[str]]:
    """Normalize CRLF -> LF and validate *reason* without truncating or stripping markup."""
    if not isinstance(reason, str):
        return "", [f"{label} doit être un texte."]
    text = reason.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > WRITE_OFF_REASON_MAX_LENGTH:
        return text, [
            f"{label} dépasse {WRITE_OFF_REASON_MAX_LENGTH} caractères "
            f"({len(text)}) : il n'est jamais tronqué — raccourcissez-le."
        ]
    if sanitize(text, max_length=WRITE_OFF_REASON_MAX_LENGTH) != text:
        return text, [
            f"{label} contient un passage entre chevrons (< … >) qui serait "
            "supprimé à l'enregistrement : retirez les chevrons."
        ]
    return text, []


def _log_write_off_refusal(invoice_id: object, operation: str, reason: str) -> None:
    """Emit PII-free ``invoice_refused`` log event for a write-off door."""
    log_invoice_event("invoice_refused", str(invoice_id or ""), outcome="refused",
                      operation=operation, reason=reason)


def _carries_event(invoice: dict, event_id: str) -> bool:
    """Return True if ``invoice['write_offs']`` already contains *event_id*."""
    events = invoice.get("write_offs")
    return isinstance(events, list) and any(
        isinstance(e, dict) and e.get("id") == event_id for e in events)


def _read_for_write_off(ref, transaction, event_id: str, expected_etag: str) -> dict:
    """Read invoice inside a write-off transaction; detect landed retry or stale etag."""
    snap = ref.get(transaction=transaction)
    if not snap.exists:
        raise _WriteOffRefused("Facture introuvable.", "introuvable")
    invoice = {**(snap.to_dict() or {}), "id": snap.id}
    if _carries_event(invoice, event_id):
        raise _WriteOffLanded(invoice)
    if not concurrency.matches(invoice, expected_etag):
        raise concurrency.StaleWrite()
    return invoice


def _refuse_unreadable(invoice: dict) -> None:
    """Raise ``_WriteOffRefused('montant_illisible')`` naming any unreadable balance field."""
    unreadable = unreadable_balance_field(invoice)
    if unreadable is not None:
        raise _WriteOffRefused(
            unreadable_amount_message(
                unreadable, "le solde ne peut pas être jugé, et rien n'a "
                "été écrit"),
            "montant_illisible")


def _register_rows(invoice_id: str, transaction) -> tuple[list[dict], list[dict]]:
    """Read admin and trust rows referencing *invoice_id* transactionally (authoritative ``id``)."""
    def _rows(collection: str) -> list[dict]:
        return [{**(d.to_dict() or {}), "id": d.id}
                for d in db.collection(collection)
                .where(filter=FieldFilter("invoice_id", "==", invoice_id))
                .stream(transaction=transaction)]
    return _rows(_ADMIN_TRANSACTIONS), _rows(_TRUST_TRANSACTIONS)


def _register_drift(
    invoice: dict, admin_rows: list[dict], trust_rows: list[dict],
) -> Optional[_WriteOffRefused]:
    """Return refusal if admin/trust ledger rows disagree with ``invoice['amount_paid']``."""
    standing = [r for r in admin_rows if _standing_admin_encaissement(r)]
    amounts = [r.get("amount") for r in standing]
    if (not all(_is_cents(a) for a in amounts)
            or sum(amounts) != int(invoice.get("amount_paid", 0))):
        return _WriteOffRefused(_DRIFT_ENCAISSEMENTS, "encaissements_discordants")
    linked = {str(r.get("trust_transaction_id") or "") for r in standing}
    if any(_standing_trust_fee_payment(r) and r.get("id") not in linked
           for r in trust_rows):
        return _WriteOffRefused(_DRIFT_FIDEICOMMIS, "fideicommis_sans_encaissement")
    return None


def _write_off_day(today: date) -> datetime:
    """Convert Montréal *today* to UTC midnight for date-only storage (Rule 5)."""
    return datetime(today.year, today.month, today.day, tzinfo=timezone.utc)


def _credit_note_counter_ref(year: int):
    """Document ref for *year*'s unseeded ``AAAA-NC`` credit-note counter."""
    return db.collection(COUNTERS_COLLECTION).document(f"notes-credit-{year:04d}")


def _next_credit_note_number(counter_snapshot, year: int) -> tuple[str, int]:
    """Allocate next ``AAAA-NC###`` number from *counter_snapshot* inside transaction."""
    return _next_invoice_number(counter_snapshot, 0, f"{year:04d}-NC")


def _landed_report(invoice: dict, event_id: str) -> dict:
    """Build write-off report from already-stored *invoice* containing *event_id*."""
    event = next(e for e in invoice.get("write_offs") or []
                 if isinstance(e, dict) and e.get("id") == event_id)
    return {"invoice": invoice, "write_off": event}


def _settle_failed_write_off(
    ref, event_id: str, *, attempted: bool, not_written: str,
) -> tuple[Optional[dict], list[str]]:
    """Verify via read-back whether a raised write-off transaction actually landed."""
    if not attempted:
        return None, [not_written]
    try:
        snap = ref.get()
    except Exception:
        return None, [concurrency.WRITE_OUTCOME_UNCERTAIN_ERROR]
    stored = {**(snap.to_dict() or {}), "id": snap.id} if snap.exists else None
    if stored is not None and _carries_event(stored, event_id):
        return _landed_report(stored, event_id), []
    return None, [not_written]


def _log_write_off_committed(event: str, invoice_id: str, report: dict) -> None:
    """Emit PII-free observability log after write-off commit."""
    written, entry = report["invoice"], report["write_off"]
    log_invoice_write_off(
        event, invoice_id,
        write_off_id=str(entry.get("id") or ""),
        reverses_id=str(entry.get("reverses_id") or "") or None,
        tax_claimed=bool(entry.get("tax_claimed")),
        via=str(entry.get("created_via") or ""),
        status=str(written.get("status") or ""),
        dossier_id=str(written.get("dossier_id") or ""),
    )


def write_off_remainder(
    invoice_id: str,
    *,
    expected_etag: str,
    reason: str = "",
    claim_tax: bool = True,
) -> tuple[Optional[dict], list[str]]:
    """Write off the full remainder of an overdue invoice (``radiation``) transactionally.

    Requires *expected_etag*; verifies lateness and admin/trust register
    reconciliation before reading/incrementing ``counters/notes-credit-{year}``,
    computes proportional GST/QST if *claim_tax*, appends to ``write_offs``, and
    settles status via :func:`_settled_status` without altering ``amount_paid``.
    """
    if not isinstance(claim_tax, bool):
        raise TypeError("claim_tax : un booléen, jamais une autre valeur")
    operation = "write_off"
    text, reason_errors = _write_off_reason_text(
        reason, label="Le motif de la radiation")
    if not isinstance(expected_etag, str):
        _log_write_off_refusal(invoice_id, operation, "version_requise")
        return None, [WRITE_OFF_VERSION_REQUIRED]
    if reason_errors:
        _log_write_off_refusal(invoice_id, operation, "motif_invalide")
        return None, reason_errors
    if not is_addressable_id(invoice_id):
        _log_write_off_refusal(invoice_id, operation, "introuvable")
        return None, ["Facture introuvable."]

    ref = db.collection(COLLECTION).document(invoice_id)
    event_id = str(uuid.uuid4())
    attempted = {"commit": False}

    @firestore.transactional
    def _apply(transaction) -> dict:
        invoice = _read_for_write_off(ref, transaction, event_id, expected_etag)
        admin_rows, trust_rows = _register_rows(invoice_id, transaction)
        today = today_mtl()
        _refuse_unreadable(invoice)
        refusal = write_off_refusal(invoice, today=today)
        if refusal:
            raise _WriteOffRefused(refusal, "pas_en_retard")
        drift = _register_drift(invoice, admin_rows, trust_rows)
        if drift is not None:
            raise drift
        remainder = balance_of(invoice)
        taxable_remainder = min(remainder, unpaid_principal_of(invoice, admin_rows))
        gst = qst = 0
        if claim_tax:
            try:
                gst, qst = write_off_tax_parts(invoice, taxable_remainder)
            except ValueError:
                raise _WriteOffRefused(
                    "Le total, la TPS ou la TVQ enregistrés sur cette facture "
                    "sont illisibles : la part de taxes de la radiation ne "
                    "peut pas être calculée, et rien n'a été écrit. La "
                    "facture doit d'abord être réparée.",
                    "taxes_illisibles") from None
        # Read credit-note counter last so any refusal aborts without touching it.
        counter_ref = _credit_note_counter_ref(today.year)
        number, next_seq = _next_credit_note_number(
            counter_ref.get(transaction=transaction), today.year)
        now = datetime.now(timezone.utc)
        event = {
            "id": event_id,
            "kind": _RADIATION,
            "date": _write_off_day(today),
            "amount": remainder,
            "gst_amount": gst,
            "qst_amount": qst,
            "tax_claimed": claim_tax,
            "reason": text,
            "reverses_id": "",
            "credit_note_number": number,
            "created_at": now,
            "created_via": provenance.current_via(),
        }
        events = list(invoice.get("write_offs") or []) + [event]
        write_off_events({"write_offs": events})
        settled = _settled_status(
            invoice, paid=int(invoice.get("amount_paid", 0)),
            written_off=written_off_of(invoice) + remainder,
            carries_write_off=True)
        updates: dict = {"write_offs": events, **provenance.update_fields(now)}
        if settled is not None:
            updates["status"] = settled
        transaction.set(counter_ref, {"seq": next_seq, "updated_at": now})
        transaction.update(ref, updates)
        attempted["commit"] = True
        return {"invoice": {**invoice, **updates}, "write_off": event}

    try:
        report = _apply(db.transaction())
    except concurrency.StaleWrite:
        _log_write_off_refusal(invoice_id, operation, "stale_etag")
        return None, [concurrency.STALE_ETAG_ERROR]
    except _WriteOffRefused as refusal:
        _log_write_off_refusal(invoice_id, operation, refusal.reason)
        return None, [str(refusal)]
    except _WriteOffLanded as landed:
        report = _landed_report(landed.invoice, event_id)
    except Exception as exc:
        # Log class only (never traceback, which may quote stored amounts).
        log_unexpected("invoice write-off failed", exc_info=False,
                       invoice_id=invoice_id, error_type=type(exc).__name__,
                       commit_attempted=attempted["commit"])
        report, errors = _settle_failed_write_off(
            ref, event_id, attempted=attempted["commit"],
            not_written=WRITE_OFF_NOT_WRITTEN)
        if errors:
            return None, errors
    provenance.note_commit(COLLECTION, invoice_id)
    _log_write_off_committed("invoice_written_off", invoice_id, report)
    return report, []


def _standing_radiation(invoice: dict, event_id: object) -> dict:
    """Return standing radiation *event_id* on *invoice*, or raise ``_WriteOffRefused``."""
    for event in standing_write_offs(invoice):
        if event["id"] == event_id:
            return event
    if any(e["kind"] == _RADIATION and e["id"] == event_id
           for e in write_off_events(invoice)):
        raise _WriteOffRefused(
            "Cette radiation est déjà annulée : une radiation ne s'annule "
            "qu'une fois. Rien n'a été écrit.", "radiation_deja_annulee")
    raise _WriteOffRefused(
        "Cette radiation est introuvable sur la facture (seule une radiation "
        "s'annule, jamais une annulation). Rien n'a été écrit.",
        "radiation_introuvable")


def reverse_write_off(
    invoice_id: str,
    event_id: str,
    *,
    expected_etag: str,
    reason: str = "",
) -> tuple[Optional[dict], list[str]]:
    """Cancel a standing radiation via an append-only ``contre_passation`` dated today.

    Leaves the original radiation and its credit-note number intact (marked
    cancelled by derivation) and reopens ``payée`` status via :func:`_settled_status`.
    """
    operation = "write_off_reversal"
    text, reason_errors = _write_off_reason_text(
        reason, label="Le motif de l'annulation de la radiation")
    if not isinstance(expected_etag, str):
        _log_write_off_refusal(invoice_id, operation, "version_requise")
        return None, [WRITE_OFF_VERSION_REQUIRED]
    if reason_errors:
        _log_write_off_refusal(invoice_id, operation, "motif_invalide")
        return None, reason_errors
    if not is_addressable_id(invoice_id):
        _log_write_off_refusal(invoice_id, operation, "introuvable")
        return None, ["Facture introuvable."]

    ref = db.collection(COLLECTION).document(invoice_id)
    reversal_id = str(uuid.uuid4())
    attempted = {"commit": False}

    @firestore.transactional
    def _apply(transaction) -> dict:
        invoice = _read_for_write_off(ref, transaction, reversal_id, expected_etag)
        _refuse_unreadable(invoice)
        radiation = _standing_radiation(invoice, event_id)
        today = today_mtl()
        now = datetime.now(timezone.utc)
        event = {
            "id": reversal_id,
            "kind": _CONTRE_PASSATION,
            "date": _write_off_day(today),
            **{name: radiation[name] for name in _WRITE_OFF_FIGURES},
            "reason": text,
            "reverses_id": radiation["id"],
            "created_at": now,
            "created_via": provenance.current_via(),
        }
        events = list(invoice.get("write_offs") or []) + [event]
        write_off_events({"write_offs": events})
        settled = _settled_status(
            invoice, paid=int(invoice.get("amount_paid", 0)),
            written_off=written_off_of(invoice) - radiation["amount"],
            carries_write_off=True)
        updates: dict = {"write_offs": events, **provenance.update_fields(now)}
        if settled is not None:
            updates["status"] = settled
        transaction.update(ref, updates)
        attempted["commit"] = True
        return {"invoice": {**invoice, **updates}, "write_off": event}

    try:
        report = _apply(db.transaction())
    except concurrency.StaleWrite:
        _log_write_off_refusal(invoice_id, operation, "stale_etag")
        return None, [concurrency.STALE_ETAG_ERROR]
    except _WriteOffRefused as refusal:
        _log_write_off_refusal(invoice_id, operation, refusal.reason)
        return None, [str(refusal)]
    except _WriteOffLanded as landed:
        report = _landed_report(landed.invoice, reversal_id)
    except Exception as exc:
        log_unexpected("invoice write-off reversal failed", exc_info=False,
                       invoice_id=invoice_id, error_type=type(exc).__name__,
                       commit_attempted=attempted["commit"])
        report, errors = _settle_failed_write_off(
            ref, reversal_id, attempted=attempted["commit"],
            not_written=WRITE_OFF_REVERSAL_NOT_WRITTEN)
        if errors:
            return None, errors
    provenance.note_commit(COLLECTION, invoice_id)
    _log_write_off_committed("invoice_write_off_reversed", invoice_id, report)
    return report, []


INTEREST_NOT_WRITTEN = (
    "Une erreur technique a empêché l'enregistrement de l'avis d'intérêts. "
    "Rien n'a été modifié.")
INTEREST_REVERSAL_NOT_WRITTEN = (
    "Une erreur technique a empêché l'annulation de l'avis d'intérêts. "
    "Rien n'a été modifié.")


def _interest_notice_counter_ref(year: int):
    """Document ref for *year*'s ``AAAA-AI`` overdue-interest counter."""
    return db.collection(COUNTERS_COLLECTION).document(
        f"{INTEREST_NOTICE_COUNTER_PREFIX}{year:04d}")


def _next_interest_notice_number(counter_snapshot, year: int) -> tuple[str, int]:
    """Allocate next ``AAAA-AI###`` number from *counter_snapshot* inside transaction."""
    return _next_invoice_number(counter_snapshot, 0, f"{year:04d}-{INTEREST_NOTICE_PREFIX}")


def _carries_interest_event(invoice: dict, event_id: str) -> bool:
    return any(isinstance(e, dict) and e.get("id") == event_id
               for e in invoice.get("interest_charges") or [])


def _interest_landed_report(invoice: dict, event_id: str) -> dict:
    event = next(e for e in invoice.get("interest_charges") or []
                 if isinstance(e, dict) and e.get("id") == event_id)
    return {"invoice": invoice, "interest_charge": event}


def _settle_failed_interest(
    ref, event_id: str, *, attempted: bool, not_written: str,
) -> tuple[Optional[dict], list[str]]:
    if not attempted:
        return None, [not_written]
    try:
        snap = ref.get()
    except Exception:
        return None, [concurrency.WRITE_OUTCOME_UNCERTAIN_ERROR]
    stored = {**(snap.to_dict() or {}), "id": snap.id} if snap.exists else None
    if stored is not None and _carries_interest_event(stored, event_id):
        return _interest_landed_report(stored, event_id), []
    return None, [not_written]


def _log_interest_committed(event: str, invoice_id: str, report: dict) -> None:
    written, entry = report["invoice"], report["interest_charge"]
    log_invoice_interest(
        event, invoice_id,
        interest_id=str(entry.get("id") or ""),
        reverses_id=str(entry.get("reverses_id") or "") or None,
        via=str(entry.get("created_via") or ""),
        status=str(written.get("status") or ""),
        dossier_id=str(written.get("dossier_id") or ""),
    )


def interest_charge_refusal(
    invoice: dict,
    *,
    today: date,
    notice_date: Optional[date] = None,
    admin_rows: Optional[list[dict]] = None,
) -> str:
    """``''`` EXACTLY when a manual ``avis_interets`` may be issued on *invoice*
    as of *today* (through *notice_date*, defaulting to *today*). PURE."""
    _montreal_day(today)
    if notice_date is not None:
        _montreal_day(notice_date)
    status = invoice.get("status", "")
    if status == "brouillon":
        return ("Cette facture est encore un brouillon : seuls les intérêts d'une "
                "facture en retard peuvent être facturés.")
    if status == "annulée":
        return "Cette facture est annulée : aucun intérêt ne peut être facturé."
    if status == "payée":
        return (f"Cette facture est « {settlement_label(invoice)} » : il n'y "
                "a plus de solde en souffrance.")
    if status != "en_retard":
        return ("Seule une facture marquée « en retard » peut faire l'objet "
                "d'un avis d'intérêts.")
    if not is_overdue(invoice, today=today):
        first = first_overdue_day(invoice)
        if first is None:
            return ("Cette facture n'a pas de date d'échéance : aucun intérêt "
                    "contractuel ne peut être calculé.")
        return (f"L'échéance de cette facture n'est pas encore passée (en retard "
                f"à compter du {first.isoformat()}).")
    if standing_write_offs(invoice):
        return ("Cette facture porte une radiation active : annulez d'abord la "
                "radiation avant de facturer des intérêts.")
    if unpaid_principal_of(invoice, admin_rows) <= 0:
        return ("Le capital de cette facture est déjà soldé : aucun intérêt "
                "supplémentaire ne peut courir.")
    p_start = interest_period_start(invoice)
    if p_start is None:
        return ("Cette facture n'a pas de date d'échéance lisible : impossible "
                "de déterminer le point de départ des intérêts.")
    n_date = notice_date if notice_date is not None else today
    if n_date > today:
        return "La date de l'avis d'intérêts ne peut pas être dans le futur."
    if n_date <= p_start:
        return (f"Aucun jour d'intérêt à courir : la date de l'avis "
                f"({n_date.isoformat()}) doit être postérieure au {p_start.isoformat()}.")
    return ""


def _standing_interest(invoice: dict, event_id: object) -> dict:
    for event in standing_interest_charges(invoice):
        if event["id"] == event_id:
            return event
    if any(e["kind"] == _AVIS_INTERETS and e["id"] == event_id
           for e in interest_charge_events(invoice)):
        raise _WriteOffRefused(
            "Cet avis d'intérêts est déjà annulé : un avis ne s'annule "
            "qu'une fois. Rien n'a été écrit.", "interet_deja_annule")
    raise _WriteOffRefused(
        "Cet avis d'intérêts est introuvable sur la facture (seul un avis "
        "actif s'annule). Rien n'a été écrit.", "interet_introuvable")


def charge_overdue_interest(
    invoice_id: str,
    *,
    expected_etag: str,
    notice_date: Optional[date] = None,
    reason: str = "",
    rate_bps: Optional[int] = None,
) -> tuple[Optional[dict], list[str]]:
    """Issue a manual TPS/TVQ-exempt overdue interest notice (« Avis d'intérêts »).

    Computes simple annual interest on ``unpaid_principal_of(invoice)`` from
    ``interest_period_start(invoice)`` through *notice_date* (defaulting to
    ``today_mtl()``), mints ``AAAA-AI###`` from ``counters/avis-interets-{year}``
    inside the transaction, and appends to ``invoice.interest_charges``.
    """
    operation = "interest_charge"
    if notice_date is not None:
        _montreal_day(notice_date)
    if rate_bps is not None:
        if (not isinstance(rate_bps, int) or isinstance(rate_bps, bool)
                or rate_bps < 0 or rate_bps > INTEREST_MAX_RATE_BPS):
            return None, ["Le taux annuel d'intérêts est invalide."]
    text, reason_errors = _write_off_reason_text(
        reason, label="La note de l'avis d'intérêts")
    if not isinstance(expected_etag, str):
        _log_write_off_refusal(invoice_id, operation, "version_requise")
        return None, [WRITE_OFF_VERSION_REQUIRED]
    if reason_errors:
        _log_write_off_refusal(invoice_id, operation, "motif_invalide")
        return None, reason_errors
    if not is_addressable_id(invoice_id):
        _log_write_off_refusal(invoice_id, operation, "introuvable")
        return None, ["Facture introuvable."]

    from models import settings as settings_model

    ref = db.collection(COLLECTION).document(invoice_id)
    settings_ref = db.collection(settings_model.COLLECTION).document(settings_model.DOC_ID)
    event_id = str(uuid.uuid4())
    attempted = {"commit": False}

    @firestore.transactional
    def _apply(transaction) -> dict:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _WriteOffRefused("Facture introuvable.", "introuvable")
        invoice = {**(snap.to_dict() or {}), "id": snap.id}
        if _carries_interest_event(invoice, event_id):
            raise _WriteOffLanded(invoice)
        if not concurrency.matches(invoice, expected_etag):
            raise concurrency.StaleWrite()
        admin_rows, trust_rows = _register_rows(invoice_id, transaction)
        today = today_mtl()
        n_date = notice_date if notice_date is not None else today
        _refuse_unreadable(invoice)
        refusal = interest_charge_refusal(
            invoice, today=today, notice_date=n_date, admin_rows=admin_rows)
        if refusal:
            raise _WriteOffRefused(refusal, "non_admissible")
        drift = _register_drift(invoice, admin_rows, trust_rows)
        if drift is not None:
            raise drift
        if rate_bps is None:
            cfg_snap = settings_ref.get(transaction=transaction)
            cfg_doc = (cfg_snap.to_dict() or {}) if cfg_snap.exists else {}
            applied_rate_bps = settings_model.interest_rate_bps_from(cfg_doc)
        else:
            applied_rate_bps = rate_bps
        if applied_rate_bps <= 0:
            raise _WriteOffRefused(
                "Aucun taux d'intérêt de retard n'est configuré : configurez-le "
                "d'abord dans Paramètres → Profil du cabinet.",
                "taux_non_configure",
            )
        p_start = interest_period_start(invoice)
        if p_start is None:
            raise _WriteOffRefused(
                "La date d'échéance de la facture est illisible.",
                "non_admissible",
            )
        days = (n_date - p_start).days
        principal = unpaid_principal_of(invoice, admin_rows)
        amount = compute_simple_interest(principal, applied_rate_bps, days)
        if amount <= 0:
            raise _WriteOffRefused(
                "Les intérêts calculés pour cette période sont inférieurs à 0,01 $.",
                "montant_nul",
            )
        counter_ref = _interest_notice_counter_ref(n_date.year)
        number, next_seq = _next_interest_notice_number(
            counter_ref.get(transaction=transaction), n_date.year)
        now = datetime.now(timezone.utc)
        event = {
            "id": event_id,
            "kind": _AVIS_INTERETS,
            "date": _write_off_day(n_date),
            "period_start": _write_off_day(p_start),
            "period_end": _write_off_day(n_date),
            "principal": principal,
            "rate_bps": applied_rate_bps,
            "days": days,
            "amount": amount,
            "interest_notice_number": number,
            "reason": text,
            "reverses_id": "",
            "created_at": now,
            "created_via": provenance.current_via(),
        }
        events = list(invoice.get("interest_charges") or []) + [event]
        interest_charge_events({"interest_charges": events})
        updates: dict = {"interest_charges": events, **provenance.update_fields(now)}
        transaction.set(counter_ref, {"seq": next_seq, "updated_at": now})
        transaction.update(ref, updates)
        attempted["commit"] = True
        return {"invoice": {**invoice, **updates}, "interest_charge": event}

    try:
        report = _apply(db.transaction())
    except concurrency.StaleWrite:
        _log_write_off_refusal(invoice_id, operation, "stale_etag")
        return None, [concurrency.STALE_ETAG_ERROR]
    except _WriteOffRefused as refusal:
        _log_write_off_refusal(invoice_id, operation, refusal.reason)
        return None, [str(refusal)]
    except _WriteOffLanded as landed:
        report = _interest_landed_report(landed.invoice, event_id)
    except Exception as exc:
        log_unexpected("invoice interest charge failed", exc_info=False,
                       invoice_id=invoice_id, error_type=type(exc).__name__,
                       commit_attempted=attempted["commit"])
        report, errors = _settle_failed_interest(
            ref, event_id, attempted=attempted["commit"],
            not_written=INTEREST_NOT_WRITTEN)
        if errors:
            return None, errors
    provenance.note_commit(COLLECTION, invoice_id)
    _log_interest_committed("invoice_interest_charged", invoice_id, report)
    return report, []


def reverse_interest_charge(
    invoice_id: str,
    event_id: str,
    *,
    expected_etag: str,
    reason: str = "",
) -> tuple[Optional[dict], list[str]]:
    """Cancel one standing ``avis_interets`` by a ``contre_passation`` dated today."""
    operation = "interest_reversal"
    text, reason_errors = _write_off_reason_text(
        reason, label="Le motif de l'annulation de l'avis d'intérêts")
    if not isinstance(expected_etag, str):
        _log_write_off_refusal(invoice_id, operation, "version_requise")
        return None, [WRITE_OFF_VERSION_REQUIRED]
    if reason_errors:
        _log_write_off_refusal(invoice_id, operation, "motif_invalide")
        return None, reason_errors
    if not is_addressable_id(invoice_id):
        _log_write_off_refusal(invoice_id, operation, "introuvable")
        return None, ["Facture introuvable."]

    ref = db.collection(COLLECTION).document(invoice_id)
    reversal_id = str(uuid.uuid4())
    attempted = {"commit": False}

    @firestore.transactional
    def _apply(transaction) -> dict:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _WriteOffRefused("Facture introuvable.", "introuvable")
        invoice = {**(snap.to_dict() or {}), "id": snap.id}
        if _carries_interest_event(invoice, reversal_id):
            raise _WriteOffLanded(invoice)
        if not concurrency.matches(invoice, expected_etag):
            raise concurrency.StaleWrite()
        _refuse_unreadable(invoice)
        notice = _standing_interest(invoice, event_id)
        if standing_write_offs(invoice):
            raise _WriteOffRefused(
                "Une radiation est inscrite sur cette facture : annulez d'abord "
                "la radiation avant d'annuler un avis d'intérêts. Rien n'a été écrit.",
                "radiation_inscrite",
            )
        standing = standing_interest_charges(invoice)
        if standing and standing[-1]["id"] != notice["id"]:
            raise _WriteOffRefused(
                "Un avis d'intérêts plus récent est encore actif : annulez "
                "d'abord le dernier avis d'intérêts avant celui-ci. Rien n'a "
                "été écrit.",
                "avis_posterieur_actif",
            )
        remaining_interest = interest_charged_of(invoice) - notice["amount"]
        if int(invoice.get("amount_paid", 0)) > int(invoice.get("amount_due", 0)) + remaining_interest:
            raise _WriteOffRefused(
                "Un paiement déjà encaissé couvre cet avis d'intérêts : contre-passez "
                "d'abord le paiement au registre. Rien n'a été écrit.",
                "paiement_couvre_interets",
            )
        today = today_mtl()
        if today < _utc_midnight_day(notice["date"]):
            raise _WriteOffRefused(
                "La date de contre-passation ne peut pas être antérieure à celle "
                "de l'avis d'intérêts.",
                "date_anterieure",
            )
        now = datetime.now(timezone.utc)
        event = {
            "id": reversal_id,
            "kind": _INTEREST_CONTRE_PASSATION,
            "date": _write_off_day(today),
            "amount": notice["amount"],
            "reason": text,
            "reverses_id": notice["id"],
            "created_at": now,
            "created_via": provenance.current_via(),
        }
        events = list(invoice.get("interest_charges") or []) + [event]
        interest_charge_events({"interest_charges": events})
        settled = _settled_status(
            {**invoice, "interest_charges": events},
            paid=int(invoice.get("amount_paid", 0)),
            written_off=written_off_of(invoice),
            carries_write_off=bool(write_off_events(invoice)),
        )
        updates: dict = {"interest_charges": events, **provenance.update_fields(now)}
        if settled is not None:
            updates["status"] = settled
        transaction.update(ref, updates)
        attempted["commit"] = True
        return {"invoice": {**invoice, **updates}, "interest_charge": event}

    try:
        report = _apply(db.transaction())
    except concurrency.StaleWrite:
        _log_write_off_refusal(invoice_id, operation, "stale_etag")
        return None, [concurrency.STALE_ETAG_ERROR]
    except _WriteOffRefused as refusal:
        _log_write_off_refusal(invoice_id, operation, refusal.reason)
        return None, [str(refusal)]
    except _WriteOffLanded as landed:
        report = _interest_landed_report(landed.invoice, reversal_id)
    except Exception as exc:
        log_unexpected("invoice interest reversal failed", exc_info=False,
                       invoice_id=invoice_id, error_type=type(exc).__name__,
                       commit_attempted=attempted["commit"])
        report, errors = _settle_failed_interest(
            ref, reversal_id, attempted=attempted["commit"],
            not_written=INTEREST_REVERSAL_NOT_WRITTEN)
        if errors:
            return None, errors
    provenance.note_commit(COLLECTION, invoice_id)
    _log_interest_committed("invoice_interest_reversed", invoice_id, report)
    return report, []


#: Editable fields on a brouillon; money, lines, client, and number remain immutable.
DRAFT_FIELDS = ("notes", "due_date")
#: Aligned with the MCP import cap so drafts remain editable on both surfaces.
DRAFT_NOTES_MAX_LENGTH = 1500


def draft_edit_refusal(invoice: dict) -> str:
    """Return ``''`` if *invoice* is a brouillon, else French refusal (shared by web and write door)."""
    status = invoice.get("status", "")
    if status == "brouillon":
        return ""
    if status == "annulée":
        return "Cette facture est annulée : elle ne se modifie plus."
    label = STATUS_LABELS.get(status, status)
    if status == "payée":
        return (
            f"Seul un brouillon se modifie : cette facture est « {label} »."
        )
    return (
        f"Seul un brouillon se modifie : cette facture est « {label} ». Une "
        "facture émise ne se corrige qu'en l'annulant — possible tant "
        "qu'aucun paiement n'y est inscrit —, puis en en émettant une "
        "nouvelle."
    )


class _DraftInvalid(Exception):
    """A changed value the draft refuses (raised in the transaction)."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


def _draft_text_errors(text: str, *, label: str, cap: int) -> list[str]:
    """Refuse oversized draft text or text that ``sanitize`` would silently strip (``''`` allowed)."""
    if len(text) > cap:
        return [
            f"{label} dépassent {cap} caractères ({len(text)}) : elles ne "
            "sont jamais tronquées — raccourcissez-les."
        ]
    if sanitize(text, max_length=cap) != text:
        return [
            f"{label} contiennent un passage entre chevrons (< … >) qui serait "
            "supprimé à l'enregistrement : retirez les chevrons."
        ]
    return []


def _parse_draft_due_date(value: object) -> tuple[Optional[datetime], list[str]]:
    """A due date as the date-only convention stores it: midnight UTC."""
    if isinstance(value, datetime):
        day = _calendar_day(value)
    elif isinstance(value, date):
        day = value
    elif isinstance(value, str) and value.strip():
        try:
            day = datetime.strptime(value.strip(), "%Y-%m-%d").date()
        except ValueError:
            return None, ["La date d'échéance est invalide (AAAA-MM-JJ attendu)."]
    else:
        return None, ["La date d'échéance est requise."]
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc), []


# {field: (French label, cap)} — the one draft text.
_DRAFT_TEXT_RULES = {
    "notes": ("Les notes", DRAFT_NOTES_MAX_LENGTH),
}


def _draft_text(value: object) -> str:
    """Normalize browser CRLF/CR line breaks to LF and strip so unchanged textarea values stay equal."""
    text = "" if value is None else str(value)
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def update_invoice_draft(
    invoice_id: str,
    changes: dict,
    *,
    expected_etag: Optional[str],
    refresh_billing_address: bool = False,
) -> tuple[Optional[dict], list[str], list[str]]:
    """Update a brouillon's allowed fields/address; returns ``(invoice, errors, changed_fields)``.

    Only actually changed fields are validated and written (empty-change replays
    return ``[]`` before checking *expected_etag* so double-submits remain no-ops).
    Commits via partial ``update()`` rather than ``set()`` so money/line fields stay
    unreachable; returns *changed_fields* so callers distinguish writes from no-ops.
    """
    changes = dict(changes or {})
    unknown = sorted(k for k in changes if k not in DRAFT_FIELDS)
    if unknown:
        return None, [
            "Champ non modifiable sur un brouillon : " + ", ".join(unknown)
            + ". Seules les notes, la date d'échéance et l'adresse de "
            "facturation se corrigent."
        ], []
    if not changes and not refresh_billing_address:
        return None, ["Aucune modification demandée."], []

    wanted: dict = {}
    errors: list[str] = []
    for key, (label, _cap) in _DRAFT_TEXT_RULES.items():
        if key not in changes:
            continue
        if not isinstance(changes[key], str):
            errors.append(f"{label} : une chaîne de caractères est attendue.")
        else:
            wanted[key] = _draft_text(changes[key])
    if "due_date" in changes:
        due, errs = _parse_draft_due_date(changes["due_date"])
        errors += errs
        wanted["due_date"] = due
    if errors:
        log_invoice_event("invoice_refused", invoice_id, outcome="refused",
                          operation="draft", reason="validation")
        return None, errors, []

    from models import partie as partie_model

    ref = db.collection(COLLECTION).document(invoice_id)

    @firestore.transactional
    def _apply(transaction) -> tuple[dict, list[str]]:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _DraftRefused("Facture introuvable.", "introuvable")
        invoice = snap.to_dict() or {}
        refusal = draft_edit_refusal(invoice)
        if refusal:
            raise _DraftRefused(refusal, "pas_un_brouillon")

        target = dict(wanted)
        if refresh_billing_address:
            client_id = str(invoice.get("client_id") or "").strip()
            if not client_id:
                raise _DraftRefused(
                    "Cette facture n'a pas de client : aucune adresse de "
                    "facturation à rafraîchir.",
                    "aucun_client",
                )
            client_snap = (
                db.collection(partie_model.COLLECTION).document(client_id)
                .get(transaction=transaction)
            )
            if not client_snap.exists:
                raise _DraftRefused(
                    "Le client de la facture est introuvable : l'adresse de "
                    "facturation ne peut pas être rafraîchie. Rien n'a été "
                    "enregistré.",
                    "client_introuvable",
                )
            target["billing_address"] = billing_address_from(
                client_snap.to_dict() or {}
            )

        # Compare under normalized LF line endings so unchanged textarea notes stay no-ops.
        changed = sorted(
            k for k, v in target.items()
            if (_draft_text(invoice.get(k)) if k in _DRAFT_TEXT_RULES
                else invoice.get(k)) != v
        )
        invalid: list[str] = []
        for key in changed:
            if key in _DRAFT_TEXT_RULES:
                label, cap = _DRAFT_TEXT_RULES[key]
                invalid += _draft_text_errors(target[key], label=label, cap=cap)
        if "due_date" in changed:
            invoice_day = _calendar_day(invoice.get("date"))
            due_day = _calendar_day(target["due_date"])
            if invoice_day and due_day < invoice_day:
                invalid.append(
                    f"La date d'échéance ({due_day.isoformat()}) précède la "
                    f"date de la facture ({invoice_day.isoformat()})."
                )
        if invalid:
            raise _DraftInvalid(invalid)
        if not changed:
            return invoice, []
        if not concurrency.matches(invoice, expected_etag):
            raise concurrency.StaleWrite()
        updates = {k: target[k] for k in changed}
        updates.update(provenance.update_fields(datetime.now(timezone.utc)))
        transaction.update(ref, updates)
        return {**invoice, **updates}, changed

    try:
        doc, changed = _apply(db.transaction())
    except concurrency.StaleWrite:
        log_invoice_event("invoice_refused", invoice_id, outcome="refused",
                          operation="draft", reason="stale_etag")
        return None, [concurrency.STALE_ETAG_ERROR], []
    except _DraftInvalid as invalid:
        log_invoice_event("invoice_refused", invoice_id, outcome="refused",
                          operation="draft", reason="validation")
        return None, list(invalid.errors), []
    except _DraftRefused as refusal:
        log_invoice_event("invoice_refused", invoice_id, outcome="refused",
                          operation="draft", reason=refusal.reason)
        return None, [str(refusal)], []
    except Exception:
        log_unexpected("invoice draft update failed")
        return None, [
            "Erreur lors de l'enregistrement du brouillon. Rien n'a été "
            "enregistré : réessayez."
        ], []
    if changed:
        provenance.note_commit(COLLECTION, invoice_id)
        log_invoice_event(
            "invoice_draft_updated", invoice_id,
            fields_changed=changed,
            billing_refreshed="billing_address" in changed,
        )
    return doc, [], changed


def delete_invoice(invoice_id: str) -> tuple[bool, str]:
    """Delete a cancelled invoice and its line items. Returns (success, error)."""
    from models.time_entry import COLLECTION as TE_COLLECTION
    from models.expense import COLLECTION as EXP_COLLECTION

    invoice = get_invoice(invoice_id)
    if not invoice:
        return False, "Facture introuvable."

    if invoice.get("status") != "annulée":
        return False, "Seule une facture annulée peut être supprimée."

    # Guard against stranded billing references; counter sequence is never decremented.
    try:
        stranded = list(
            db.collection(TE_COLLECTION)
            .where(filter=FieldFilter("invoice_id", "==", invoice_id))
            .limit(1)
            .stream()
        ) or list(
            db.collection(EXP_COLLECTION)
            .where(filter=FieldFilter("invoice_id", "==", invoice_id))
            .limit(1)
            .stream()
        )
        if stranded:
            return False, (
                "Des entrées de temps ou des dépenses référencent encore cette "
                "facture. Elles doivent être libérées avant la suppression."
            )
    except Exception as exc:
        logger.error(
            "delete_invoice: reference check failed for %s: %s",
            sanitize_log_value(invoice_id), exc,
        )
        return False, "Erreur lors de la vérification des références. Veuillez réessayer."

    try:
        items_ref = (
            db.collection(COLLECTION)
            .document(invoice_id)
            .collection(LINE_ITEMS_SUB)
            .stream()
        )
        for item_doc in items_ref:
            item_doc.reference.delete()

        db.collection(COLLECTION).document(invoice_id).delete()
        return True, ""
    except Exception:
        log_unexpected("invoice delete failed")
        return False, "Erreur lors de la suppression. Veuillez réessayer."


# Local alias for module callers.
_aggregation_values = aggregation_values


def _invoice_calendar_day(inv: dict) -> Optional[date]:
    """Return the invoice's stored date-only calendar day (midnight UTC)."""
    raw = inv.get("date")
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc).date() if raw.tzinfo else raw.date()
    if isinstance(raw, date):
        return raw
    return None


def billed_totals_from(invoices: list[dict], *, today: date) -> dict[str, int]:
    """Sum before-tax billed revenue (``subtotal_fees`` + ``subtotal_expenses``)
    across ``REVENUE_STATUSES`` for the Montréal calendar month and quarter
    containing *today* (same billed-basis rule as ``models/financial_statements``)."""
    month_start = today.replace(day=1)
    if today.month == 12:
        month_end = date(today.year, 12, 31)
    else:
        month_end = date(today.year, today.month + 1, 1) - timedelta(days=1)
    q_first = 3 * ((today.month - 1) // 3) + 1
    quarter_start = date(today.year, q_first, 1)
    if q_first + 2 == 12:
        quarter_end = date(today.year, 12, 31)
    else:
        quarter_end = date(today.year, q_first + 3, 1) - timedelta(days=1)

    month_cents = 0
    quarter_cents = 0
    for inv in invoices:
        if inv.get("status") not in REVENUE_STATUSES:
            continue
        inv_day = _invoice_calendar_day(inv)
        if inv_day is None:
            continue
        net_billed = (
            int(inv.get("subtotal_fees") or 0)
            + int(inv.get("subtotal_expenses") or 0)
        )
        if month_start <= inv_day <= month_end:
            month_cents += net_billed
        if quarter_start <= inv_day <= quarter_end:
            quarter_cents += net_billed
    return {"month": month_cents, "quarter": quarter_cents}


def outstanding_totals_from(invoices: list[dict]) -> dict[str, int]:
    """Sum live unpaid balances (``balance_of``) per issued status over *invoices*."""
    return {
        status: sum(balance_of(inv) for inv in invoices if inv.get("status") == status)
        for status in _ISSUED_STATUSES
    }


def get_dashboard_invoice_pulse_strict(today: date) -> dict:
    """Single strict invoice read feeding both dashboard invoice tiles:
    billed revenue (month / quarter) and outstanding balances by status."""
    invoices = list_invoices_strict(None)
    return {
        "billed": billed_totals_from(invoices, today=today),
        "outstanding": outstanding_totals_from(invoices),
    }


def get_outstanding_totals_strict() -> dict[str, int]:
    """Return live unpaid balances ``{status: cents}`` across ``_ISSUED_STATUSES`` (strict).

    Computes ``balance_of`` in Python over one strict read rather than Firestore
    aggregations (``amount_due`` stays frozen after payments and no index supports
    subtracting two fields); raises on read/truncation or amount errors.
    """
    return outstanding_totals_from(list_invoices_strict(None))


def get_outstanding_totals() -> dict[str, int]:
    """Fail-open display variant of :func:`get_outstanding_totals_strict` (zeros on error)."""
    try:
        return get_outstanding_totals_strict()
    except Exception as exc:
        # Log exception type only: message may quote stored values.
        logger.warning("get_outstanding_totals: failed: %s", type(exc).__name__)
        return dict.fromkeys(_ISSUED_STATUSES, 0)


def get_outstanding_total() -> int:
    """Return total unpaid balance across issued invoices (fails open to 0)."""
    return sum(get_outstanding_totals().values())


def get_invoice_summary(dossier_id: str, invoices: Optional[list[dict]] = None) -> dict:
    """Return dossier billing totals (excluding ``annulée``); raises on malformed ``write_offs``."""
    if invoices is None:
        invoices = list_invoices(dossier_id=dossier_id)
    total_invoiced = 0
    total_paid = 0
    total_written_off = 0
    count = 0

    for inv in invoices:
        if inv.get("status") == "annulée":
            continue
        count += 1
        written_off = written_off_of(inv)
        total_invoiced += inv.get("total", 0)
        total_written_off += written_off
        if inv.get("status") == "payée":
            total_paid += inv.get("total", 0) - written_off

    return {
        "count": count,
        "total_invoiced": total_invoiced,
        "total_paid": total_paid,
        "total_written_off": total_written_off,
        "total_outstanding": total_invoiced - total_paid - total_written_off,
    }
