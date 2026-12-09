"""Invoice, credit-note, and overdue-interest-notice ``.docx`` context builder.

Pure (no Firestore, no Flask). Maps a stored invoice + line items to
``.values`` (``facture.*`` plus catalog headers), ``.rows`` (table regions),
and ``.conditions`` (``si_*``). Reads stored money without tax arithmetic
(exact integer-cent summation only for disbursement subtotals and
``W - TPS - TVQ`` on credit notes).

Optional ``payments`` (``InvoicePayments``) and ``trust_balance_cents`` are
supplied only when a template prints them, keeping fill fingerprints stable for
templates that do not. Standing write-offs render as ``Note de crédit <num>``
payment rows (cancelled write-offs and cancellations are excluded).

Declared exception to « one source per list »: :data:`PAYMENT_SOURCE_LABELS`
adapts ``models.admin_ledger.VALID_METHODS`` for client-facing documents
(pinned by ``tests/test_invoice_lifecycle.py`` so this module imports no models).
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Iterable, Optional

from utils.format_en import (
    format_cents_en,
    format_cents_en_parens,
    format_date_en,
    format_hours_en,
    format_rate_en,
)
from utils.format_fr import (
    format_cents_fr,
    format_cents_fr_parens,
    format_date_fr,
    format_hours_fr,
    format_rate_fr,
)
from utils.template_fields import (
    CATALOG,
    CREDIT_NOTE_INVOICE_FIELDS,
    FLAT_ALIASES,
    INTEREST_NOTICE_INVOICE_FIELDS,
    normalize_lang,
    resolve_values,
)

# The invoice stores GST ×100 and QST ×1000 (models.invoice) — see
# utils.format_fr.format_rate_fr.
_GST_SCALE = 100
_QST_SCALE = 1000

# ── Payments ───────────────────────────────────────────────────────────────
PAYMENT_REGION = "ligne_paiement"
PAYMENT_FLAG = "si_paiements"
#: Row-scoped fields of ``ligne_paiement`` emitted by :func:`_payment_rows`.
PAYMENT_ROW_FIELDS = ("p.date", "p.source", "p.montant")
#: Live balance printed after payment rows on notes or after credit on credit notes.
BALANCE_FIELD = "facture.solde_restant"
#: Presence of any of these triggers loading and rendering payments
#: (:func:`prints_payments`; block markers are excluded by PLACEHOLDER_RE).
PAYMENT_FIELDS = PAYMENT_ROW_FIELDS + (BALANCE_FIELD,)
#: ``p.source`` for trust-drawn encaissements and imported-invoice provisions.
PAYMENT_SOURCE_TRUST = "Fidéicommis"
#: ``p.source`` prefix for standing write-offs, followed by credit-note number.
PAYMENT_SOURCE_CREDIT_NOTE = "Note de crédit"
#: ``p.source`` of every other encaissement, by its ``method`` (the module
#: docstring declares this vocabulary). A method outside it prints the
#: « autre » wording: the row is a payment either way.
PAYMENT_SOURCE_LABELS = {
    "chèque": "Chèque",
    "virement": "Virement",
    "prélèvement": "Prélèvement",
    "dépôt_direct": "Dépôt direct",
    "carte": "Carte",
    "comptant": "Comptant",
    "autre": "Paiement",
}
PAYMENT_SOURCE_TRUST_EN = "Trust"
PAYMENT_SOURCE_CREDIT_NOTE_EN = "Credit note"
PAYMENT_SOURCE_LABELS_EN = {
    "chèque": "Cheque",
    "virement": "Wire transfer",
    "prélèvement": "Direct debit",
    "dépôt_direct": "Direct deposit",
    "carte": "Card",
    "comptant": "Cash",
    "autre": "Payment",
}
#: The client's trust balance in the invoice's dossier, at generation —
#: given, hence printable, only when a template names it
#: (:func:`prints_trust_balance`).
TRUST_BALANCE_FIELD = "facture.solde_fideicommis"

# ── Credit note ────────────────────────────────────────────────────────────
#: ``nc.*`` keys emitted by :func:`build_credit_note_context`.
CREDIT_NOTE_FIELDS = (
    "nc.numero",
    "nc.date",
    "nc.motif",
    "nc.montant_avant_taxes",
    "nc.tps",
    "nc.tvq",
    "nc.total",
)

INTEREST_NOTICE_FIELDS = (
    "ai.numero",
    "ai.date",
    "ai.periode_debut",
    "ai.periode_fin",
    "ai.jours",
    "ai.capital",
    "ai.taux",
    "ai.montant",
    "ai.motif",
)


@dataclass
class InvoiceContext:
    values: dict[str, str] = field(default_factory=dict)
    rows: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    conditions: dict[str, bool] = field(default_factory=dict)


@dataclass(frozen=True)
class InvoicePayments:
    """Standing payments and write-offs printed on an invoice.

    ``receipts`` holds standing encaissements oldest-first; ``balance_cents`` is
    the pre-verified live balance (``models.invoice.balance_of``); ``write_offs``
    holds standing write-offs only (never cancelled entries or cancellations).
    """

    receipts: list[dict]
    balance_cents: int
    write_offs: list[dict] = field(default_factory=list)


def prints_payments(placeholders) -> bool:
    """True when a template prints the payments: its placeholder inventory
    names one of :data:`PAYMENT_FIELDS`. Exact names, as the fill matches
    them (row fields case-sensitively, ``facture.*`` values by key)."""
    return any(name in PAYMENT_FIELDS for name in (placeholders or ()))


def prints_trust_balance(placeholders) -> bool:
    """True when a template prints :data:`TRUST_BALANCE_FIELD` (its exact
    name in the placeholder inventory)."""
    return TRUST_BALANCE_FIELD in (placeholders or ())


def _as_date(value) -> Optional[date]:
    """A stored date-only field (midnight-UTC datetime) → its UTC calendar date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _date_str(value, lang: str = "fr") -> str:
    d = _as_date(value)
    if not d:
        return ""
    return format_date_en(d) if normalize_lang(lang) == "en" else format_date_fr(d)


def _partie_from_billing_address(billing: dict) -> dict:
    """Synthetic organization partie from the invoice's ``billing_address`` snapshot.

    Fallback when the client partie was deleted so document generation never fails.
    """
    billing = billing or {}
    return {
        "type": "organization",
        "organization_name": billing.get("name", ""),
        "address_street": billing.get("street", ""),
        "address_unit": billing.get("unit", ""),
        "address_city": billing.get("city", ""),
        "address_province": billing.get("province", ""),
        "address_postal_code": billing.get("postal_code", ""),
        "address_country": "Canada",
        "contact_role": "client",
    }


def _facture_values(
    invoice: dict, line_items: list[dict], *, lang: str = "fr"
) -> dict[str, str]:
    """Build ``facture.*`` scalar fields from stored invoice values (no tax math)."""
    is_en = normalize_lang(lang) == "en"
    fmt_cents = format_cents_en if is_en else format_cents_fr
    fmt_cents_parens = format_cents_en_parens if is_en else format_cents_fr_parens
    fmt_hours = format_hours_en if is_en else format_hours_fr
    fmt_rate = format_rate_en if is_en else format_rate_fr

    fees = [li for li in line_items if li.get("type") == "fee"]
    expenses = [li for li in line_items if li.get("type") != "fee"]
    taxable = [e for e in expenses if e.get("taxable", True)]
    non_taxable = [e for e in expenses if not e.get("taxable", True)]

    # Derived subtotals — exact integer-cent addition.
    st_tx = sum(int(e.get("amount", 0) or 0) for e in taxable)
    st_ntx = sum(int(e.get("amount", 0) or 0) for e in non_taxable)

    total_hours = sum(float(f.get("hours") or 0) for f in fees)
    rates = {r for f in fees if (r := int(f.get("rate") or 0)) > 0}
    taux_horaire = fmt_cents(next(iter(rates))) if len(rates) == 1 else ""

    return {
        "facture.numero": invoice.get("invoice_number", ""),
        "facture.date": _date_str(invoice.get("date"), lang=lang),
        "facture.date_echeance": _date_str(invoice.get("due_date"), lang=lang),
        "facture.sous_total_honoraires": fmt_cents(invoice.get("subtotal_fees", 0)),
        "facture.sous_total_debours_tx": fmt_cents(st_tx),
        "facture.sous_total_debours_ntx": fmt_cents(st_ntx),
        "facture.total_honoraires": fmt_cents(invoice.get("subtotal_fees", 0)),
        "facture.total_debours_tx": fmt_cents(st_tx),
        "facture.total_debours_ntx": fmt_cents(st_ntx),
        "facture.total_avant_taxes": fmt_cents(invoice.get("subtotal", 0)),
        "facture.tps_taux": fmt_rate(invoice.get("gst_rate", 500), _GST_SCALE),
        "facture.tps_numero": invoice.get("gst_number", ""),
        "facture.tps_montant": fmt_cents(invoice.get("gst_amount", 0)),
        "facture.tvq_taux": fmt_rate(invoice.get("qst_rate", 9975), _QST_SCALE),
        "facture.tvq_numero": invoice.get("qst_number", ""),
        "facture.tvq_montant": fmt_cents(invoice.get("qst_amount", 0)),
        "facture.total_apres_taxes": fmt_cents(invoice.get("total", 0)),
        "facture.avances_fideicommis": fmt_cents_parens(
            invoice.get("retainer_applied", 0)
        ),
        "facture.solde": fmt_cents(invoice.get("amount_due", 0)),
        "facture.nombre_heures": fmt_hours(total_hours),
        "facture.taux_horaire": taux_horaire,
    }


def _build_rows(
    line_items: list[dict], *, lang: str = "fr"
) -> dict[str, list[dict[str, str]]]:
    """Split line items into the three region row-lists, in line-item order."""
    is_en = normalize_lang(lang) == "en"
    fmt_cents = format_cents_en if is_en else format_cents_fr
    fmt_hours = format_hours_en if is_en else format_hours_fr
    honoraire: list[dict] = []
    debours_tx: list[dict] = []
    debours_ntx: list[dict] = []
    for li in line_items:
        date_str = _date_str(li.get("date"), lang=lang)
        description = li.get("description", "") or ""
        if li.get("type") == "fee":
            honoraire.append({
                "h.date": date_str,
                "h.description": description,
                "h.temps": fmt_hours(li.get("hours") or 0),
            })
        else:
            row = {
                "d.date": date_str,
                "d.description": description,
                "d.cout": fmt_cents(li.get("amount", 0)),
            }
            (debours_tx if li.get("taxable", True) else debours_ntx).append(row)
    return {
        "ligne_honoraire": honoraire,
        "ligne_debours_tx": debours_tx,
        "ligne_debours_ntx": debours_ntx,
    }


def _payment_source(receipt: dict, *, lang: str = "fr") -> str:
    """« Fidéicommis » / « Trust » for a trust receipt, else its method wording."""
    is_en = normalize_lang(lang) == "en"
    if receipt.get("trust_transaction_id"):
        return PAYMENT_SOURCE_TRUST_EN if is_en else PAYMENT_SOURCE_TRUST
    labels = PAYMENT_SOURCE_LABELS_EN if is_en else PAYMENT_SOURCE_LABELS
    return labels.get(receipt.get("method") or "", labels["autre"])


def _write_off_source(write_off: dict, *, lang: str = "fr") -> str:
    """Format ``« Note de crédit <num> »`` / ``« Credit note <num> »``."""
    prefix = (
        PAYMENT_SOURCE_CREDIT_NOTE_EN
        if normalize_lang(lang) == "en"
        else PAYMENT_SOURCE_CREDIT_NOTE
    )
    return f"{prefix} {write_off['credit_note_number']}"


def _payment_rows(
    invoice: dict,
    receipts: list[dict],
    write_offs: Iterable[dict] = (),
    *,
    lang: str = "fr",
) -> list[dict[str, str]]:
    """Build ``ligne_paiement`` rows, oldest first.

    Orders imported-invoice provision (``retainer_applied``), standing
    encaissements, and standing write-offs (``Note de crédit <num>``) stably by
    UTC calendar day (date-only values at UTC midnight, never ``to_mtl``).
    """
    is_en = normalize_lang(lang) == "en"
    fmt_date = format_date_en if is_en else format_date_fr
    fmt_cents_parens = format_cents_en_parens if is_en else format_cents_fr_parens
    trust_label = PAYMENT_SOURCE_TRUST_EN if is_en else PAYMENT_SOURCE_TRUST
    entries = []
    retainer = int(invoice.get("retainer_applied", 0) or 0)
    if retainer > 0:
        entries.append((_as_date(invoice.get("date")), trust_label, retainer))
    for receipt in receipts:
        entries.append((
            _as_date(receipt.get("date")),
            _payment_source(receipt, lang=lang),
            int(receipt.get("amount", 0) or 0),
        ))
    for write_off in write_offs:
        entries.append((
            _as_date(write_off.get("date")),
            _write_off_source(write_off, lang=lang),
            int(write_off.get("amount", 0) or 0),
        ))
    entries.sort(key=lambda entry: entry[0] or date.min)
    return [
        {
            "p.date": fmt_date(day) if day else "",
            "p.source": source,
            "p.montant": fmt_cents_parens(amount),
        }
        for day, source, amount in entries
    ]


def _header_values(
    invoice: dict,
    *,
    firm: dict,
    destinataire: Optional[dict],
    dossier: Optional[dict],
    today: date,
    lang: str = "fr",
) -> dict[str, str]:
    """Resolve shared document headers via the template field catalog.

    Uses ``billing_address`` fallback if ``destinataire`` is ``None``, resolving
    both canonical names and flat aliases so notes, credit notes, and letters
    share one resolution path.
    """
    dest = destinataire or _partie_from_billing_address(invoice.get("billing_address") or {})
    return resolve_values(
        list(CATALOG) + list(FLAT_ALIASES),
        dossier=dossier,
        client=None,
        adverse=None,
        destinataire=dest,
        firm=firm or {},
        today=today,
        lang=lang,
    )


def build_invoice_context(
    invoice: dict,
    line_items: list[dict],
    *,
    firm: dict,
    destinataire: Optional[dict],
    dossier: Optional[dict],
    today: date,
    payments: Optional[InvoicePayments] = None,
    trust_balance_cents: Optional[int] = None,
    lang: str = "fr",
) -> InvoiceContext:
    """Build the note-d'honoraires context from a stored invoice.

    Optional ``payments`` and ``trust_balance_cents`` populate payment rows and
    trust balance when present; omitting them leaves earlier contexts untouched.
    """
    is_en = normalize_lang(lang) == "en"
    fmt_cents = format_cents_en if is_en else format_cents_fr
    values = _header_values(invoice, firm=firm, destinataire=destinataire,
                            dossier=dossier, today=today, lang=lang)
    values.update(_facture_values(invoice, line_items, lang=lang))

    # Fall back to dossier hourly rate when billed items have mixed/no rates.
    if not values.get("facture.taux_horaire") and dossier and dossier.get("hourly_rate"):
        values["facture.taux_horaire"] = fmt_cents(int(dossier["hourly_rate"]))

    rows = _build_rows(line_items, lang=lang)
    conditions = {
        "si_honoraires": bool(rows["ligne_honoraire"]),
        "si_debours_tx": bool(rows["ligne_debours_tx"]),
        "si_debours_ntx": bool(rows["ligne_debours_ntx"]),
    }
    if payments is not None:
        values[BALANCE_FIELD] = fmt_cents(payments.balance_cents)
        rows[PAYMENT_REGION] = _payment_rows(
            invoice, payments.receipts, payments.write_offs, lang=lang
        )
        conditions[PAYMENT_FLAG] = bool(rows[PAYMENT_REGION])
    if trust_balance_cents is not None:
        values[TRUST_BALANCE_FIELD] = fmt_cents(trust_balance_cents)
    return InvoiceContext(values=values, rows=rows, conditions=conditions)


def build_credit_note_context(
    invoice: dict,
    write_off: dict,
    *,
    firm: dict,
    destinataire: Optional[dict],
    dossier: Optional[dict],
    today: date,
    balance_cents: int,
    lang: str = "fr",
) -> InvoiceContext:
    """Build the credit note context for one standing *write_off* of *invoice*.

    Resolves shared headers, ``CREDIT_NOTE_INVOICE_FIELDS``, *balance_cents*
    after credit, and ``CREDIT_NOTE_FIELDS`` (date-only UTC day, exact
    ``W - TPS - TVQ`` pre-tax amount). No table rows or conditions.
    """
    is_en = normalize_lang(lang) == "en"
    fmt_cents = format_cents_en if is_en else format_cents_fr
    values = _header_values(invoice, firm=firm, destinataire=destinataire,
                            dossier=dossier, today=today, lang=lang)
    from_invoice = _facture_values(invoice, [], lang=lang)
    values.update({name: from_invoice[name]
                   for name in CREDIT_NOTE_INVOICE_FIELDS if name in from_invoice})
    values[BALANCE_FIELD] = fmt_cents(balance_cents)
    amount = int(write_off["amount"])
    gst = int(write_off["gst_amount"])
    qst = int(write_off["qst_amount"])
    values.update({
        "nc.numero": str(write_off["credit_note_number"]),
        "nc.date": _date_str(write_off.get("date"), lang=lang),
        "nc.motif": str(write_off.get("reason") or ""),
        "nc.montant_avant_taxes": fmt_cents(amount - gst - qst),
        "nc.tps": fmt_cents(gst),
        "nc.tvq": fmt_cents(qst),
        "nc.total": fmt_cents(amount),
    })
    return InvoiceContext(values=values, rows={}, conditions={})


def build_interest_notice_context(
    invoice: dict,
    interest_charge: dict,
    *,
    firm: dict,
    destinataire: Optional[dict],
    dossier: Optional[dict],
    today: date,
    balance_cents: int,
    lang: str = "fr",
) -> InvoiceContext:
    """Build the overdue interest notice context for one standing ``avis_interets`` event."""
    is_en = normalize_lang(lang) == "en"
    fmt_cents = format_cents_en if is_en else format_cents_fr
    fmt_rate = format_rate_en if is_en else format_rate_fr
    values = _header_values(invoice, firm=firm, destinataire=destinataire,
                            dossier=dossier, today=today, lang=lang)
    from_invoice = _facture_values(invoice, [], lang=lang)
    values.update({name: from_invoice[name]
                   for name in INTEREST_NOTICE_INVOICE_FIELDS if name in from_invoice})
    values[BALANCE_FIELD] = fmt_cents(balance_cents)
    values.update({
        "ai.numero": str(interest_charge["interest_notice_number"]),
        "ai.date": _date_str(interest_charge.get("date"), lang=lang),
        "ai.periode_debut": _date_str(interest_charge.get("period_start"), lang=lang),
        "ai.periode_fin": _date_str(interest_charge.get("period_end"), lang=lang),
        "ai.jours": str(int(interest_charge["days"])),
        "ai.capital": fmt_cents(int(interest_charge["principal"])),
        "ai.taux": fmt_rate(int(interest_charge["rate_bps"]), _GST_SCALE),
        "ai.montant": fmt_cents(int(interest_charge["amount"])),
        "ai.motif": str(interest_charge.get("reason") or ""),
    })
    return InvoiceContext(values=values, rows={}, conditions={})
