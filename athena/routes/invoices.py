"""Invoice management routes — list, create, detail, write-offs, and exports.

Creation pre-fills UTC today (Rule 5 exception matching `models/invoice.py`);
lateness (`today_mtl`), balance readability, and write-off eligibility are
annotated route-side so templates compare no dates or raw amounts.
"""

from datetime import datetime, timezone
from typing import Optional

from flask import (
    Blueprint,
    Response,
    redirect,
    render_template,
    request,
    url_for,
)
from markupsafe import escape

from auth import login_required
from pagination import (
    PAGE_SIZE,
    cursor_pagination,
    paginate,
    parse_trail,
    resolve_page,
    total_pages_of,
)
from security import safe_internal_redirect, sanitize
from utils import storage_identity
from utils.cabinet import cabinet_dict
from utils.deadlines import today_mtl, today_utc
from utils.format_fr import format_rate_fr
from models.invoice import (
    BALANCE_FIELD_LABELS,
    DRAFT_FIELDS,
    DRAFT_NOTES_MAX_LENGTH,
    INTEREST_NOTICE_PREFIX,
    InterestChargesUnreadable,
    STATUS_LABELS,
    VALID_STATUSES,
    WRITE_OFF_REASON_MAX_LENGTH,
    WriteOffsUnreadable,
    # Statuses whose lateness is judged by is_overdue.
    _ISSUED_STATUSES,
    available_transitions,
    balance_of,
    billing_address_from,
    charge_overdue_interest,
    compute_simple_interest,
    count_invoices_page,
    create_invoice,
    days_overdue,
    delete_invoice,
    draft_edit_refusal,
    expense_split,
    first_overdue_day,
    get_invoice,
    get_invoice_strict,
    get_invoice_with_items,
    interest_charge_events,
    interest_charge_refusal,
    interest_charged_of,
    interest_period_start,
    list_invoices,
    list_invoices_page,
    list_line_items,
    number_year_warning,
    reverse_interest_charge,
    reverse_write_off,
    settlement_label,
    standing_interest_charges,
    standing_write_offs,
    unpaid_principal_of,
    unreadable_amount_message,
    unreadable_balance_field,
    update_invoice_draft,
    update_status,
    void_invoice_report,
    write_off_events,
    write_off_refusal,
    write_off_remainder,
    write_off_tax_parts,
    written_off_of,
)
from models.admin_ledger import (
    METHOD_LABELS,
    TX_STATUS_LABELS,
    list_invoice_receipts,
    list_invoice_receipts_strict,
)
from models.audit_event import record_deletion
from models.doc_template import active_template_has_en
from models.trust import list_invoice_fee_payments
from models.dossier import get_dossier, list_dossiers
from models.folder import get_folder
from models.partie import get_partie
from models.time_entry import get_unbilled_time_entries
from models.expense import get_unbilled_expenses
from models import settings as settings_model
from routes import edit_conflict
from services import avis_interets, note_credit, note_honoraires
from routes._helpers import is_htmx, parse_date_input, redirect_after_post

invoices_bp = Blueprint("invoices", __name__, url_prefix="/factures")


_is_htmx = is_htmx


_parse_date = parse_date_input


def _template_context() -> dict:
    """Return shared template context for invoice views (snapshotted tax numbers live on each invoice)."""
    return {"status_labels": STATUS_LABELS}


# ── Invoice list ─────────────────────────────────────────────────────────


@invoices_bp.route("/")
@login_required
def invoice_list() -> str:
    """Render the invoice list with optional filters."""
    status_filter = request.args.get("status", "")
    # Normalize invalid status values so list, pagination, and exports agree.
    if status_filter not in VALID_STATUSES:
        status_filter = ""
    dossier_id = request.args.get("dossier_id", "").strip()
    date_from = _parse_date(request.args.get("date_from", ""))
    date_to = _parse_date(request.args.get("date_to", ""))

    if dossier_id:
        # Dossier-scoped fallback bounded by dossier invoice count (no composite index).
        page = request.args.get("page", 1, type=int)
        invoices = list_invoices(
            status_filter=status_filter or None,
            dossier_id=dossier_id,
            date_from=date_from,
            date_to=date_to,
        )
        invoices, pagination = paginate(invoices, page)
        pagination["url"] = url_for("invoices.invoice_list")
        pagination["target"] = "#invoice-rows"
        # The filter inputs travel via hx-include; dossier_id is not a form
        # field, so it must ride along explicitly on next/prev clicks.
        pagination["extra_vals"] = {"dossier_id": dossier_id}
    else:
        # Default browse path: Firestore-native cursor pagination
        # (~PAGE_SIZE reads per page). Status and the date range are
        # pushed server-side by list_invoices_page.
        cursor = request.args.get("cursor", "") or None
        trail = parse_trail(request.args.get("trail", ""))
        # Count on cursor path only; fails open to None so leap controls hide.
        total = count_invoices_page(
            status_filter=status_filter or None,
            date_from=date_from,
            date_to=date_to,
        )
        page_no, page_offset = resolve_page(
            request.args.get("page", type=int),
            total_pages_of(total),
            has_cursor=bool(cursor),
        )
        if page_offset:
            cursor, trail = None, []
        invoices, next_cursor = list_invoices_page(
            status_filter=status_filter or None,
            date_from=date_from,
            date_to=date_to,
            limit=PAGE_SIZE,
            cursor=cursor,
            offset=page_offset,
        )
        # No extra_vals needed: pagination links hx-include
        # "#filters input, #filters select", which carries the active
        # status + date filters on every next/prev click.
        pagination = cursor_pagination(
            cursor=cursor,
            trail=trail,
            next_cursor=next_cursor,
            url=url_for("invoices.invoice_list"),
            target="#invoice-rows",
            page=page_no,
            total=total,
        )

    # Annotate live balance, Montréal-day lateness (Rule 5), readability, and settlement label.
    today = today_mtl()
    for inv in invoices:
        illisible = unreadable_balance_field(inv)
        if illisible is None:
            inv["_balance"] = balance_of(inv)
            inv["_days_overdue"] = days_overdue(inv, today=today)
            inv["_status_label"] = settlement_label(inv)
        else:
            inv["_balance"] = None
            inv["_days_overdue"] = 0
            inv["_status_label"] = STATUS_LABELS.get(inv.get("status", ""),
                                                     inv.get("status", ""))
        inv["_illisible"] = (BALANCE_FIELD_LABELS.get(illisible, illisible)
                             if illisible else "")

    ctx = _template_context()
    ctx.update(
        invoices=invoices,
        status_filter=status_filter,
        dossier_id=dossier_id,
        date_from=request.args.get("date_from", ""),
        date_to=request.args.get("date_to", ""),
        pagination=pagination,
        # A refusal forwarded by the invoice sheet when it could not show
        # its invoice (invoice_detail): free text, sanitized, then
        # autoescaped — at the sheet's own cap.
        erreur=sanitize(request.args.get("erreur", ""), max_length=500),
    )

    if _is_htmx():
        return render_template("invoices/_invoice_rows.html", **ctx)

    return render_template("invoices/list.html", **ctx)


# ── Invoice creation flow ────────────────────────────────────────────────


@invoices_bp.route("/new")
@login_required
def invoice_new() -> str:
    """Step 1: Select a dossier, then show unbilled items."""
    dossier_id = request.args.get("dossier_id", "").strip()
    return_to = safe_internal_redirect(request.args.get("return_to"), "")

    ctx = _template_context()
    ctx["return_to"] = return_to

    if not dossier_id:
        # Show dossier selector
        dossiers = list_dossiers(status_filter="actif")
        ctx["dossiers"] = dossiers
        ctx["errors"] = []
        return render_template("invoices/create.html", **ctx)

    # Load dossier + unbilled items
    dossier = get_dossier(dossier_id)
    if not dossier:
        ctx["dossiers"] = list_dossiers(status_filter="actif")
        ctx["errors"] = ["Dossier introuvable."]
        return render_template("invoices/create.html", **ctx)

    unbilled_entries = get_unbilled_time_entries(dossier_id)
    unbilled_expenses = get_unbilled_expenses(dossier_id)

    # Get first client info for billing address
    client_partie = None
    billing_address = {"name": "", "street": "", "unit": "", "city": "", "province": "QC", "postal_code": ""}
    clients = dossier.get("clients", [])
    if clients:
        client_partie = get_partie(clients[0].get("id", ""))
        if client_partie:
            billing_address = billing_address_from(client_partie)

    # Rule 5 exception: invoice future-date guard measures against UTC day.
    today = today_utc()

    ctx.update(
        dossier=dossier,
        unbilled_entries=unbilled_entries,
        unbilled_expenses=unbilled_expenses,
        billing_address=billing_address,
        client_name=clients[0].get("name", "") if clients else "",
        client_id=clients[0].get("id", "") if clients else "",
        invoice_date=today.strftime("%Y-%m-%d"),
        errors=[],
    )
    return render_template("invoices/create.html", **ctx)


@invoices_bp.route("/unbilled/<dossier_id>")
@login_required
def unbilled_items(dossier_id: str) -> str:
    """HTMX endpoint: return unbilled items for a dossier."""
    dossier = get_dossier(dossier_id)
    if not dossier:
        return '<p class="text-red-600 text-sm">Dossier introuvable.</p>', 404

    unbilled_entries = get_unbilled_time_entries(dossier_id)
    unbilled_expenses = get_unbilled_expenses(dossier_id)

    # Get client info
    clients = dossier.get("clients", [])
    billing_address = {"name": "", "street": "", "unit": "", "city": "", "province": "QC", "postal_code": ""}
    if clients:
        client_partie = get_partie(clients[0].get("id", ""))
        if client_partie:
            billing_address = billing_address_from(client_partie)

    # No invoice date here: the partial renders none (the form's own field
    # carries it, pre-filled by invoice_new).
    ctx = _template_context()
    ctx.update(
        dossier=dossier,
        unbilled_entries=unbilled_entries,
        unbilled_expenses=unbilled_expenses,
        billing_address=billing_address,
        client_name=clients[0].get("name", "") if clients else "",
        client_id=clients[0].get("id", "") if clients else "",
        errors=[],
    )
    return render_template("invoices/_unbilled_items.html", **ctx)


@invoices_bp.route("/", methods=["POST"])
@login_required
def invoice_create() -> str:
    """Handle invoice creation form submission."""
    f = request.form
    dossier_id = f.get("dossier_id", "").strip()
    return_to = safe_internal_redirect(f.get("return_to"), "")

    dossier = get_dossier(dossier_id)
    if not dossier:
        ctx = _template_context()
        ctx["dossiers"] = list_dossiers(status_filter="actif")
        ctx["errors"] = ["Dossier introuvable."]
        ctx["return_to"] = return_to
        return render_template("invoices/create.html", **ctx)

    # Collect selected items
    selected_entry_ids = f.getlist("selected_entries")
    selected_expense_ids = f.getlist("selected_expenses")

    # Build client info
    clients = dossier.get("clients", [])
    client_name = clients[0].get("name", "") if clients else ""
    client_id = clients[0].get("id", "") if clients else ""

    billing_address = {"name": "", "street": "", "unit": "", "city": "", "province": "QC", "postal_code": ""}
    if client_id:
        client_partie = get_partie(client_id)
        if client_partie:
            billing_address = billing_address_from(client_partie)

    # Snapshot cabinet TPS/TVQ numbers at issuance; retainer stays 0 at creation.
    _cab = cabinet_dict()

    data = {
        "dossier_id": dossier_id,
        "dossier_file_number": dossier.get("file_number", ""),
        "dossier_title": dossier.get("title", ""),
        "client_id": client_id,
        "client_name": client_name,
        "billing_address": billing_address,
        "date": _parse_date(f.get("invoice_date", "")),
        "due_date": _parse_date(f.get("due_date", "")),
        "notes": f.get("notes", "").strip(),
        "gst_number": _cab.get("gst_number", ""),
        "qst_number": _cab.get("qst_number", ""),
    }

    # Require all selected items to still be unbilled atomically.
    invoice, errors = create_invoice(
        dossier_id, selected_entry_ids, selected_expense_ids, data,
        require_all_sources=True,
    )

    if errors:
        unbilled_entries = get_unbilled_time_entries(dossier_id)
        unbilled_expenses = get_unbilled_expenses(dossier_id)
        # Preserve submitted item selection on refusal (only among still-unbilled items).
        chosen_entries = set(selected_entry_ids)
        chosen_expenses = set(selected_expense_ids)
        ctx = _template_context()
        ctx.update(
            dossier=dossier,
            unbilled_entries=unbilled_entries,
            unbilled_expenses=unbilled_expenses,
            billing_address=billing_address,
            client_name=client_name,
            client_id=client_id,
            invoice_date=f.get("invoice_date", ""),
            errors=errors,
            return_to=return_to,
            initial_entry_ids=[e.get("id") for e in unbilled_entries
                               if e.get("id") in chosen_entries],
            initial_expense_ids=[e.get("id") for e in unbilled_expenses
                                 if e.get("id") in chosen_expenses],
            form_due_date=f.get("due_date", ""),
            form_notes=f.get("notes", ""),
        )
        return render_template("invoices/create.html", **ctx)

    # Prefer return_to unless number-year mismatch warning requires the detail sheet.
    fallback = url_for("invoices.invoice_detail", invoice_id=invoice["id"])
    target = return_to or fallback
    warning = number_year_warning(
        invoice.get("date"), invoice.get("invoice_number", "")
    )
    if warning:
        target = url_for(
            "invoices.invoice_detail", invoice_id=invoice["id"], message=warning
        )
    return redirect_after_post(target)


# ── Invoice detail ───────────────────────────────────────────────────────


def _unreadable_alone(invoice: dict, field: str) -> bool:
    """Return whether *field* alone fails balance parsing (avoids hiding readable sibling fields)."""
    return unreadable_balance_field({field: invoice.get(field, 0)}) is not None


#: Display labels matching `invoice.WRITE_OFF_KINDS` order.
WRITE_OFF_KIND_LABELS = {
    "radiation": "Radiation",
    "contre_passation": "Annulation de radiation",
}
#: Credit note status labels (cancelled write-offs keep their number).
CREDIT_NOTE_STANDING, CREDIT_NOTE_CANCELLED = "en vigueur", "annulée"


_INTEREST_KIND_LABELS = {
    "avis_interets": "Avis d'intérêts",
    "contre_passation": "Annulation",
}


def _interest_rows(invoice: dict, *, can_cancel: bool) -> Optional[list[dict]]:
    """The sheet's « Avis d'intérêts » rows in stored order (``None`` if unreadable)."""
    try:
        events = interest_charge_events(invoice)
        standing_list = standing_interest_charges(invoice)
        standing = {e["id"] for e in standing_list}
    except InterestChargesUnreadable:
        return None
    latest_standing_id = standing_list[-1]["id"] if standing_list else None
    has_standing_radiation = False
    paid = due = total_interest = 0
    if can_cancel:
        has_standing_radiation = bool(standing_write_offs(invoice))
        paid = int(invoice.get("amount_paid") or 0)
        due = int(invoice.get("amount_due") or 0)
        total_interest = interest_charged_of(invoice)
    numbers = {
        e["id"]: e["interest_notice_number"]
        for e in events
        if e["kind"] == "avis_interets"
    }
    rates = {
        e["id"]: int(e["rate_bps"])
        for e in events
        if e["kind"] == "avis_interets"
    }
    rows = []
    for event in events:
        is_notice = event["kind"] == "avis_interets"
        stands = is_notice and event["id"] in standing
        target_id = event["id"] if is_notice else event["reverses_id"]
        bps = rates.get(target_id, 0)
        amt = int(event["amount"])
        can_cancel_row = (
            can_cancel
            and stands
            and event["id"] == latest_standing_id
            and not has_standing_radiation
            and paid <= due + (total_interest - amt)
        )
        rows.append({
            "id": event["id"],
            "is_notice": is_notice,
            "kind_label": _INTEREST_KIND_LABELS[event["kind"]],
            "date": event["date"].strftime("%Y-%m-%d"),
            "period_start": event["period_start"].strftime("%Y-%m-%d") if is_notice else "",
            "period_end": event["period_end"].strftime("%Y-%m-%d") if is_notice else "",
            "days": int(event["days"]) if is_notice else 0,
            "principal": int(event["principal"]) if is_notice else 0,
            "rate_text": format_rate_fr(bps, 100) if bps else "",
            "amount": amt,
            "interest_notice_number": numbers.get(target_id, ""),
            "state": ("en vigueur" if stands else "annulé") if is_notice else "",
            "standing": stands,
            "can_cancel": can_cancel_row,
            "can_generate": can_cancel and stands,
            "reason": str(event.get("reason") or ""),
        })
    return rows


def _write_off_rows(invoice: dict, *, can_cancel: bool) -> Optional[list[dict]]:
    """Format write-off history rows and action flags; return None if unreadable."""
    try:
        events = write_off_events(invoice)
        standing = {e["id"] for e in standing_write_offs(invoice)}
    except WriteOffsUnreadable:
        return None
    numbers = {e["id"]: e["credit_note_number"] for e in events
               if e["kind"] == "radiation"}
    rows = []
    for event in events:
        radiation = event["kind"] == "radiation"
        stands = radiation and event["id"] in standing
        rows.append({
            "id": event["id"],
            "radiation": radiation,
            "kind_label": WRITE_OFF_KIND_LABELS[event["kind"]],
            "date": event["date"].strftime("%Y-%m-%d"),
            "amount": event["amount"],
            "gst": event["gst_amount"],
            "qst": event["qst_amount"],
            "tax_claimed": event["tax_claimed"],
            "credit_note_number": numbers.get(
                event["id"] if radiation else event["reverses_id"], ""),
            "state": ((CREDIT_NOTE_STANDING if stands else CREDIT_NOTE_CANCELLED)
                      if radiation else ""),
            "standing": stands,
            "can_cancel": can_cancel and stands,
            "can_generate": can_cancel and stands,
            "reason": str(event.get("reason") or ""),
        })
    return rows


@invoices_bp.route("/<invoice_id>")
@login_required
def invoice_detail(invoice_id: str) -> str:
    """Render the invoice data sheet (stored figures plus derived live balance)."""
    invoice, items = get_invoice_with_items(invoice_id)
    if not invoice:
        # Forward ?erreur= to list if detail cannot show this invoice.
        erreur = sanitize(request.args.get("erreur", ""), max_length=500)
        return redirect(url_for("invoices.invoice_list",
                                erreur=erreur or None))

    # Split by type. Everything that is not a fee is a disbursement — the
    # same rule utils/invoice_docx.py applies. Matching on == "expense"
    # would let a line item of any other type vanish from a page whose whole
    # purpose is to show what the invoice holds.
    fee_items = [i for i in items if i.get("type") == "fee"]
    expense_items = [i for i in items if i.get("type") != "fee"]

    # Read-only linked payments (new payments are recorded in Administration). Fail open to [].
    paiements = list_invoice_receipts(invoice_id)

    # Compute allowed status transitions from model authority (Montréal day, Rule 5).
    today = today_mtl()
    # Strict readability check gates balance, lateness, transitions, and actions.
    illisible = unreadable_balance_field(invoice)
    if illisible is None:
        transitions = available_transitions(
            invoice, today=today, receipts=paiements)
        if "annulée" in transitions:
            # Check standing trust fee payment whose fail-open admin recette failed before voiding.
            transitions = available_transitions(
                invoice, today=today, receipts=paiements,
                trust_payments=list_invoice_fee_payments(invoice_id),
            )
        # La ligne « Retard » de la fiche : le nombre de jours et le premier
        # jour de retard, dérivés par le modèle — rien quand la facture n'est
        # pas en retard (jours à 0).
        retard_jours = days_overdue(invoice, today=today)
        retard_depuis = first_overdue_day(invoice) if retard_jours else None
        # amount_due is frozen at issuance; the live balance is derived.
        balance = balance_of(invoice)
        # Write-off eligibility checked via model on Montréal today (Rule 5).
        status_label = settlement_label(invoice)
        written_off = written_off_of(invoice)
        can_write_off = not write_off_refusal(invoice, today=today)
        interest_charged = interest_charged_of(invoice)
        can_charge_interest = not interest_charge_refusal(
            invoice, today=today, admin_rows=paiements)
    else:
        transitions, retard_jours, retard_depuis, balance = (), 0, None, None
        status_label = STATUS_LABELS.get(invoice.get("status", ""),
                                         invoice.get("status", ""))
        written_off, can_write_off = 0, False
        interest_charged, can_charge_interest = 0, False
    # Chaque radiation et chaque annulation, lues par le modèle ; « Annuler
    # la radiation » sur chaque radiation en vigueur, quand la fiche peut
    # juger la facture (la porte refuse un montant illisible).
    radiations = _write_off_rows(invoice, can_cancel=illisible is None)
    interest_notices = _interest_rows(invoice, can_cancel=illisible is None)

    ctx = _template_context()
    ctx.update(
        invoice=invoice,
        fee_items=fee_items,
        expense_items=expense_items,
        transitions=transitions,
        retard_jours=retard_jours,
        retard_depuis=retard_depuis,
        balance=balance,
        status_label=status_label,
        written_off=written_off,
        can_write_off=can_write_off,
        radiations=radiations,
        interest_charged=interest_charged,
        can_charge_interest=can_charge_interest,
        interest_notices=interest_notices,
        radiation_debout=any(r["standing"] for r in radiations or ()),
        # The unreadable amount, when there is one: the notice names it in
        # French; the « Retard » line says « illisible » where the model
        # judges lateness; each amount the sheet prints itself (« Montant dû
        # à l'émission », « Encaissé ») is asked of the model ALONE, so one
        # unreadable amount never hides the other's figure, nor reaches the
        # cents filter, whose int() would raise.
        avis_illisible=(unreadable_amount_message(
            illisible, "son solde et son statut ne peuvent pas être jugés")
            if illisible else ""),
        retard_illisible=(illisible is not None
                          and invoice.get("status", "") in _ISSUED_STATUSES),
        du_illisible=_unreadable_alone(invoice, "amount_due"),
        paye_illisible=_unreadable_alone(invoice, "amount_paid"),
        # Rates as STORED on this invoice (GST ×100, QST ×1000) rather than
        # today's statutory rates hardcoded in the markup — an invoice issued
        # under a different rate must read back under that rate.
        gst_rate_display=format_rate_fr(invoice.get("gst_rate") or 0, 100),
        qst_rate_display=format_rate_fr(invoice.get("qst_rate") or 0, 1000),
        paiements=paiements,
        method_labels=METHOD_LABELS,
        tx_status_labels=TX_STATUS_LABELS,
        note_template_has_en=_active_template_has_en("note_honoraires"),
        credit_note_template_has_en=_active_template_has_en("note_credit"),
        interest_template_has_en=_active_template_has_en("avis_interets"),
        default_doc_lang=_client_doc_lang(invoice),
        # A brouillon is corrected on its own page (notes, due date, billing
        # address) — never its figures.
        can_edit_draft=not draft_edit_refusal(invoice),
        return_to=safe_internal_redirect(request.args.get("return_to"), ""),
        # Rebond des actions de la fiche (statut, annulation, suppression) :
        # leur refus —
        # ou ce qu'une annulation a laissé de côté — revient ici en bandeau.
        # htmx n'échange que les 2xx, et ces boutons sont des formulaires
        # pleine page : une redirection est la seule voie qui s'affiche.
        erreur=sanitize(request.args.get("erreur", ""), max_length=500),
        message=sanitize(request.args.get("message", ""), max_length=2000),
    )
    return render_template("invoices/detail.html", **ctx)


# ── Draft correction ────────────────────────────────────────────────────


def _draft_form_values(invoice: dict) -> dict:
    """Format stored draft fields for the edit form (date-only via strftime, never to_mtl)."""
    due = invoice.get("due_date")
    return {
        "id": invoice.get("id", ""),
        "etag": invoice.get("etag") or "",
        "notes": invoice.get("notes", "") or "",
        "due_date": due.strftime("%Y-%m-%d") if hasattr(due, "strftime") else "",
        "refresh_billing_address": False,
    }


def _render_draft_form(
    invoice: dict,
    form: dict,
    *,
    errors: Optional[list[str]] = None,
    conflict: Optional[dict] = None,
) -> str:
    ctx = _template_context()
    ctx.update(
        invoice=invoice,
        form=form,
        errors=errors or [],
        conflict=conflict,
        notes_max=DRAFT_NOTES_MAX_LENGTH,
    )
    return render_template("invoices/draft_form.html", **ctx)


@invoices_bp.route("/<invoice_id>/brouillon")
@login_required
def invoice_draft_edit(invoice_id: str) -> str:
    """The correction form of a brouillon — notes, due date, and a fresh
    snapshot of the client's billing address. Never its figures."""
    invoice = get_invoice(invoice_id)
    if not invoice:
        return redirect(url_for("invoices.invoice_list"))
    refusal = draft_edit_refusal(invoice)
    if refusal:
        return _back_to_detail(invoice_id, erreur=refusal)
    return _render_draft_form(invoice, _draft_form_values(invoice))


@invoices_bp.route("/<invoice_id>/brouillon", methods=["POST"])
@login_required
def invoice_draft_update(invoice_id: str) -> str:
    """Save draft edits guarded by etag; redirect to detail if no longer draft."""
    expected = edit_conflict.submitted_etag()
    f = request.form
    # Merge by presence (present empty erases; absent preserves stored value).
    changes = {k: f[k] for k in DRAFT_FIELDS if k in f}
    refresh = f.get("refresh_billing_address") == "on"
    _doc, errors, _changed = update_invoice_draft(
        invoice_id, changes,
        expected_etag=expected, refresh_billing_address=refresh,
    )
    if not errors:
        return _back_to_detail(invoice_id)

    errors, conflict, etag = edit_conflict.resolve_refusal(
        errors,
        submitted=expected,
        reread=lambda: get_invoice(invoice_id),
        compare_url=url_for("invoices.invoice_detail", invoice_id=invoice_id),
    )
    current = get_invoice(invoice_id)
    if not current:
        # Redirect to detail (or list if unreadable) via Rule 8.
        return _back_to_detail(invoice_id, erreur=" ".join(errors))
    refusal = draft_edit_refusal(current)
    if refusal:
        return _back_to_detail(invoice_id, erreur=refusal)
    # The submitted values where the POST carried them, the stored ones
    # otherwise — a field the POST left out was left alone by the model.
    form = {
        **_draft_form_values(current),
        **changes,
        "id": invoice_id,
        "etag": etag,
        "refresh_billing_address": refresh,
    }
    return _render_draft_form(current, form, errors=errors, conflict=conflict)


# ── Note d'honoraires (Word) ─────────────────────────────────────────────


def _note_error(message: str) -> str:
    """HTMX error fragment (200 so HTMX swaps it per Rule 8)."""
    return (
        '<div class="p-3 text-sm text-red-600 bg-red-50 border border-red-200 '
        f'rounded-xl">{escape(message)}</div>'
    )


def _note_location(doc: dict, folder: Optional[dict]) -> dict:
    """Build display location dict (`folder_path`, `at_root`) from generated note and folder."""
    dossier_id = str(doc.get("dossier_id") or "")
    if folder is None and doc.get("folder_id") and dossier_id:
        folder = get_folder(dossier_id, doc["folder_id"])
    name = str((folder or {}).get("name") or "").strip()
    path = name
    parent_id = (folder or {}).get("parent_folder_id")
    if name and parent_id and dossier_id:
        parent_name = str((get_folder(dossier_id, parent_id) or {})
                          .get("name") or "").strip()
        if parent_name:
            path = f"{parent_name} › {name}"
    return {"folder_path": path, "at_root": not doc.get("folder_id")}


def _active_template_has_en(kind: str) -> bool:
    """Fail-open display helper: whether the designated active template has an EN stream."""
    return active_template_has_en(kind)


def _client_doc_lang(invoice: dict) -> str:
    """Default document language for *invoice* (« en » when client.language == 'en')."""
    client_id = invoice.get("client_id") or ""
    if not client_id:
        return "fr"
    client = get_partie(client_id)
    return "en" if (client or {}).get("language") == "en" else "fr"


def _submitted_doc_lang() -> tuple[str, Optional[str]]:
    raw = (request.form.get("lang") or "fr").strip().lower() or "fr"
    if raw not in ("fr", "en"):
        return "", "Langue de document non valide."
    return raw, None


@invoices_bp.route("/<invoice_id>/note-docx", methods=["POST"])
@login_required
def invoice_note_docx(invoice_id: str) -> Response | str:
    """Fill active note_honoraires template and file a new .docx in Mandat › Factures."""
    lang, lang_err = _submitted_doc_lang()
    if lang_err:
        return _note_error(lang_err) if _is_htmx() else _back_to_detail(invoice_id, erreur=lang_err)
    lang_kw = {"lang": "en"} if lang == "en" else {}
    try:
        note = note_honoraires.generer_note_honoraires(
            invoice_id,
            regenerate=True,
            resolve_uid=storage_identity.request_uid,
            **lang_kw,
        )
    except note_honoraires.NoteRefusee as refusal:
        return _note_error(refusal.message)
    doc = note.document

    if not _is_htmx():
        return redirect(url_for("documents.document_detail", document_id=doc["id"]))
    return render_template(
        "invoices/_note_generated.html",
        generated={
            "heading": "Note d'honoraires générée",
            "display_name": doc.get("display_name", ""),
            "detail_url": url_for("documents.document_detail", document_id=doc["id"]),
            "download_url": url_for("documents.document_download", document_id=doc["id"]),
            **_note_location(doc, note.folder),
        },
    )


@invoices_bp.route("/<invoice_id>/radiation/<event_id>/note-de-credit",
                   methods=["POST"])
@login_required
def invoice_credit_note_docx(invoice_id: str, event_id: str) -> Response | str:
    """Generate credit-note .docx for a standing radiation (reuses copy if unchanged)."""
    lang, lang_err = _submitted_doc_lang()
    if lang_err:
        return _note_error(lang_err) if _is_htmx() else _back_to_detail(invoice_id, erreur=lang_err)
    lang_kw = {"lang": "en"} if lang == "en" else {}
    try:
        note = note_credit.generer_note_credit(
            invoice_id, event_id, resolve_uid=storage_identity.request_uid, **lang_kw)
    except note_credit.NoteRefusee as refusal:
        if _is_htmx():
            return _note_error(refusal.message)
        return _back_to_detail(invoice_id, erreur=refusal.message)
    doc = note.document
    if not _is_htmx():
        return redirect(url_for("documents.document_detail", document_id=doc["id"]))
    number = str(note.write_off.get("credit_note_number") or "")
    return render_template(
        "invoices/_note_generated.html",
        generated={
            "heading": (f"Note de crédit {number} déjà versée au dossier"
                        if note.reused else f"Note de crédit {number} générée"),
            "display_name": doc.get("display_name", ""),
            "detail_url": url_for("documents.document_detail", document_id=doc["id"]),
            "download_url": url_for("documents.document_download", document_id=doc["id"]),
            **_note_location(doc, note.folder),
        },
    )


@invoices_bp.route("/<invoice_id>/interets/<event_id>/avis", methods=["POST"])
@login_required
def invoice_interest_notice_docx(invoice_id: str, event_id: str) -> Response | str:
    """« Générer l'avis d'intérêts » — fill the active avis_interets template
    and file the .docx in « Mandat › Factures »."""
    lang, lang_err = _submitted_doc_lang()
    if lang_err:
        return _note_error(lang_err) if _is_htmx() else _back_to_detail(invoice_id, erreur=lang_err)
    lang_kw = {"lang": "en"} if lang == "en" else {}
    try:
        generated = avis_interets.generer_avis_interets(
            invoice_id, event_id, resolve_uid=storage_identity.request_uid, **lang_kw)
    except avis_interets.NoteRefusee as refusal:
        if _is_htmx():
            return _note_error(refusal.message)
        return _back_to_detail(invoice_id, erreur=refusal.message)
    doc = generated.document
    if not _is_htmx():
        return redirect(url_for("documents.document_detail", document_id=doc["id"]))
    number = str(generated.interest_charge.get("interest_notice_number") or "")
    return render_template(
        "invoices/_note_generated.html",
        generated={
            "heading": (f"Avis d'intérêts {number} déjà versé au dossier"
                        if generated.reused else f"Avis d'intérêts {number} généré"),
            "display_name": doc.get("display_name", ""),
            "detail_url": url_for("documents.document_detail", document_id=doc["id"]),
            "download_url": url_for("documents.document_download", document_id=doc["id"]),
            **_note_location(doc, generated.folder),
        },
    )


# ── Status transitions ──────────────────────────────────────────────────


def _back_to_detail(invoice_id: str, **params: str):
    """Redirect action refusals or warnings back to invoice detail via banner (Rule 8)."""
    return redirect_after_post(url_for(
        "invoices.invoice_detail", invoice_id=invoice_id,
        **{k: v for k, v in params.items() if v},
    ))


@invoices_bp.route("/<invoice_id>/status", methods=["POST"])
@login_required
def invoice_update_status(invoice_id: str) -> str:
    """Update invoice status (never to « annulée » — that is /void)."""
    expected = edit_conflict.submitted_etag()
    new_status = request.form.get("status", "").strip()
    success, error = update_status(invoice_id, new_status, expected_etag=expected)
    if not success:
        return _back_to_detail(invoice_id, erreur=error)
    return _back_to_detail(invoice_id)


def _void_outcome_message(report: dict) -> str:
    """What a successful void left aside, in French — '' when nothing was.

    Ids only: they are what the lawyer needs to find the rows, and they
    carry no client data.
    """
    parts = []
    foreign = report.get("foreign_source_ids") or []
    missing = report.get("missing_source_ids") or []
    if foreign:
        parts.append(
            f"{len(foreign)} entrée(s) ou déboursé(s) de cette facture sont "
            "aujourd'hui portés à une AUTRE facture et n'ont pas été "
            f"touchés : {', '.join(foreign)}."
        )
    if missing:
        parts.append(
            f"{len(missing)} source(s) de ses lignes n'existent plus — rien à "
            f"libérer : {', '.join(missing)}."
        )
    if not parts:
        return ""
    return "Facture annulée. " + " ".join(parts)


@invoices_bp.route("/<invoice_id>/void", methods=["POST"])
@login_required
def invoice_void(invoice_id: str) -> str:
    """Void an invoice and release linked entries/expenses."""
    expected = edit_conflict.submitted_etag()
    report, errors = void_invoice_report(invoice_id, expected_etag=expected)
    if errors:
        return _back_to_detail(invoice_id, erreur=errors[0])
    return _back_to_detail(invoice_id, message=_void_outcome_message(report))


# ── Write-offs: « Radier le solde », « Annuler la radiation » ───────────


def _write_off_unavailable(invoice: dict, today) -> str:
    """Return empty string if invoice can be written off on *today*, else French error."""
    illisible = unreadable_balance_field(invoice)
    if illisible is not None:
        return unreadable_amount_message(
            illisible, "son solde ne peut pas être radié")
    return write_off_refusal(invoice, today=today)


def _write_off_form_values(invoice_id: str, invoice: dict) -> dict:
    """Return initial write-off form values (TPS/TVQ claimed checked by default)."""
    return {"id": invoice_id, "etag": invoice.get("etag") or "",
            "reason": "", "claim_tax": True}


def _render_write_off_form(
    invoice: dict,
    form: dict,
    *,
    today,
    errors: Optional[list[str]] = None,
    conflict: Optional[dict] = None,
) -> str:
    """Render write-off form with model-computed remainder, tax parts, and credit-note series."""
    remainder = balance_of(invoice)
    receipts = list_invoice_receipts(invoice["id"])
    taxable_remainder = min(remainder, unpaid_principal_of(invoice, receipts))
    try:
        gst_part, qst_part = write_off_tax_parts(invoice, taxable_remainder)
    except ValueError:
        gst_part = qst_part = None
    ctx = _template_context()
    ctx.update(
        invoice=invoice,
        form=form,
        errors=errors or [],
        conflict=conflict,
        remainder=remainder,
        gst_part=gst_part,
        qst_part=qst_part,
        write_off_day=today.strftime("%Y-%m-%d"),
        credit_note_series=f"{today.year:04d}-NC",
        reason_max=WRITE_OFF_REASON_MAX_LENGTH,
    )
    return render_template("invoices/radiation.html", **ctx)


@invoices_bp.route("/<invoice_id>/radiation")
@login_required
def invoice_write_off_form(invoice_id: str) -> str:
    """« Radier le solde » — the form, offered only when the model would
    write the remainder off today; otherwise back to the sheet, with why."""
    invoice = get_invoice(invoice_id)
    if not invoice:
        return redirect(url_for("invoices.invoice_list"))
    invoice = {**invoice, "id": invoice_id}
    today = today_mtl()
    refusal = _write_off_unavailable(invoice, today)
    if refusal:
        return _back_to_detail(invoice_id, erreur=refusal)
    return _render_write_off_form(
        invoice, _write_off_form_values(invoice_id, invoice), today=today)


@invoices_bp.route("/<invoice_id>/radiation", methods=["POST"])
@login_required
def invoice_write_off(invoice_id: str) -> str:
    """Write off the invoice remainder guarded by expected_etag (Rule 7/8)."""
    expected = edit_conflict.submitted_etag()
    f = request.form
    reason = f.get("reason", "")
    claim_tax = f.get("claim_tax") == "on"
    report, errors = write_off_remainder(
        invoice_id, expected_etag=expected, reason=reason, claim_tax=claim_tax)
    if not errors:
        number = str(report["write_off"].get("credit_note_number") or "")
        return _back_to_detail(
            invoice_id, message=f"Solde radié : note de crédit {number}.")

    errors, conflict, etag = edit_conflict.resolve_refusal(
        errors,
        submitted=expected,
        reread=lambda: get_invoice(invoice_id),
        compare_url=url_for("invoices.invoice_detail", invoice_id=invoice_id),
    )
    current = get_invoice(invoice_id)
    if not current:
        return _back_to_detail(invoice_id, erreur=" ".join(errors))
    current = {**current, "id": invoice_id}
    today = today_mtl()
    unavailable = _write_off_unavailable(current, today)
    if unavailable:
        # dict.fromkeys: the door's own refusal is often the model's same
        # sentence — said once.
        return _back_to_detail(
            invoice_id, erreur=" ".join(dict.fromkeys([*errors, unavailable])))
    form = {"id": invoice_id, "etag": etag, "reason": reason,
            "claim_tax": claim_tax}
    return _render_write_off_form(current, form, today=today, errors=errors,
                                  conflict=conflict)


def _cancelled_credit_note(report: dict) -> str:
    """The number of the credit note a committed reversal cancelled — its
    radiation's, found in the invoice as written."""
    cancelled = report["write_off"].get("reverses_id")
    for event in report["invoice"].get("write_offs") or ():
        if isinstance(event, dict) and event.get("id") == cancelled:
            return str(event.get("credit_note_number") or "")
    return ""


@invoices_bp.route("/<invoice_id>/radiation/<event_id>/annulation", methods=["POST"])
@login_required
def invoice_write_off_reversal(invoice_id: str, event_id: str) -> str:
    """Cancel a standing radiation guarded by expected_etag; credit note keeps its number."""
    expected = edit_conflict.submitted_etag()
    report, errors = reverse_write_off(
        invoice_id, event_id, expected_etag=expected,
        reason=request.form.get("reason", ""))
    if errors:
        return _back_to_detail(invoice_id, erreur=" ".join(errors))
    number = _cancelled_credit_note(report)
    written = report["invoice"]
    try:
        label = settlement_label(written)
    except (TypeError, ValueError):
        # After the commit, never a 500 over a label: the bare status's.
        label = STATUS_LABELS.get(written.get("status", ""), written.get("status", ""))
    return _back_to_detail(
        invoice_id,
        message=(f"Radiation annulée : la note de crédit {number} est annulée, "
                 f"et la facture est « {label} »."))


# ── Avis d'intérêts ──────────────────────────────────────────────────────


def _interest_unavailable(invoice: dict, today) -> str:
    illisible = unreadable_balance_field(invoice)
    if illisible is not None:
        return unreadable_amount_message(
            illisible, "les intérêts ne peuvent pas être calculés")
    try:
        receipts = list_invoice_receipts_strict(invoice["id"])
    except Exception:
        return (
            "Les paiements inscrits sur cette facture n'ont pas pu être lus : "
            "les intérêts ne peuvent pas être calculés."
        )
    return interest_charge_refusal(invoice, today=today, admin_rows=receipts)


def _render_interest_form(
    invoice: dict,
    form: dict,
    *,
    today,
    errors: Optional[list[str]] = None,
    conflict: Optional[dict] = None,
) -> str:
    form_errors = list(errors or [])
    try:
        receipts = list_invoice_receipts_strict(invoice["id"])
        principal = unpaid_principal_of(invoice, receipts)
    except Exception:
        principal = 0
        form_errors.append(
            "Les paiements inscrits sur cette facture n'ont pas pu être lus : "
            "le calcul du capital impayé est indisponible."
        )
    p_start = interest_period_start(invoice)
    parsed = parse_date_input(form.get("notice_date") or "")
    n_date = parsed.date() if parsed else today
    rate_unreadable = False
    try:
        rate_bps = settings_model.cabinet_interest_rate_bps()
    except settings_model.CabinetIllisible:
        rate_bps = 0
        rate_unreadable = True
        form_errors.append(
            "Le profil du cabinet n'a pas pu être lu — impossible de lire le taux d'intérêt."
        )
    days = max(0, (n_date - p_start).days) if (p_start and n_date <= today) else 0
    estimated = (
        compute_simple_interest(principal, rate_bps, days)
        if rate_bps > 0 and n_date <= today else 0
    )
    ctx = _template_context()
    ctx.update(
        invoice=invoice,
        form=form,
        errors=form_errors,
        conflict=conflict,
        today=today.strftime("%Y-%m-%d"),
        principal=principal,
        period_start=p_start.strftime("%Y-%m-%d") if p_start else "",
        notice_date=n_date.strftime("%Y-%m-%d"),
        days=days,
        rate_bps=1 if rate_unreadable else rate_bps,
        rate_text=(
            "Indisponible" if rate_unreadable
            else (format_rate_fr(rate_bps, 100) if rate_bps > 0 else "")
        ),
        estimated_amount=estimated,
        interest_series=f"{n_date.year:04d}-{INTEREST_NOTICE_PREFIX}",
        reason_max=WRITE_OFF_REASON_MAX_LENGTH,
    )
    return render_template("invoices/interets.html", **ctx)


@invoices_bp.route("/<invoice_id>/interets")
@login_required
def invoice_interest_form(invoice_id: str) -> str:
    """« Facturer des intérêts » — manual overdue simple interest form."""
    invoice = get_invoice(invoice_id)
    if not invoice:
        return redirect(url_for("invoices.invoice_list"))
    invoice = {**invoice, "id": invoice_id}
    today = today_mtl()
    refusal = _interest_unavailable(invoice, today)
    if refusal:
        return _back_to_detail(invoice_id, erreur=refusal)
    try:
        settings_model.cabinet_interest_rate_bps()
    except settings_model.CabinetIllisible:
        return _back_to_detail(
            invoice_id,
            erreur="Le profil du cabinet n'a pas pu être lu — impossible de lire le taux d'intérêt.",
        )
    requested_date = (request.args.get("notice_date") or "").strip()
    parsed = parse_date_input(requested_date)
    notice_day_str = parsed.strftime("%Y-%m-%d") if parsed else today.strftime("%Y-%m-%d")
    form = {
        "id": invoice_id,
        "etag": invoice.get("etag") or "",
        "notice_date": notice_day_str,
        "reason": "",
    }
    return _render_interest_form(invoice, form, today=today)


@invoices_bp.route("/<invoice_id>/interets", methods=["POST"])
@login_required
def invoice_interest_charge(invoice_id: str) -> str:
    """Issue a manual overdue interest notice (``invoice.charge_overdue_interest``)."""
    expected = edit_conflict.submitted_etag()
    f = request.form
    notice_date_raw = (f.get("notice_date") or "").strip()
    reason = f.get("reason", "")
    parsed = parse_date_input(notice_date_raw)
    if not parsed:
        try:
            current = get_invoice_strict(invoice_id)
        except Exception:
            return _back_to_detail(
                invoice_id,
                erreur="La facture n'a pas pu être lue — réessayez.")
        if not current:
            return redirect_after_post(
                url_for("invoices.invoice_list"),
                erreur="Facture introuvable.")
        current = {**current, "id": invoice_id}
        today = today_mtl()
        unavailable = _interest_unavailable(current, today)
        if unavailable:
            return _back_to_detail(invoice_id, erreur=unavailable)
        return _render_interest_form(
            current,
            {"id": invoice_id, "etag": expected, "notice_date": notice_date_raw, "reason": reason},
            today=today,
            errors=["Une date d'avis valide (AAAA-MM-JJ) est requise."],
        )

    report, errors = charge_overdue_interest(
        invoice_id,
        expected_etag=expected,
        notice_date=parsed.date(),
        reason=reason,
    )
    if not errors:
        number = str(report["interest_charge"].get("interest_notice_number") or "")
        return _back_to_detail(
            invoice_id, message=f"Avis d'intérêts {number} facturé.")

    errors, conflict, etag = edit_conflict.resolve_refusal(
        errors,
        submitted=expected,
        reread=lambda: get_invoice(invoice_id),
        compare_url=url_for("invoices.invoice_detail", invoice_id=invoice_id),
    )
    current = get_invoice(invoice_id)
    if not current:
        return _back_to_detail(invoice_id, erreur=" ".join(errors))
    current = {**current, "id": invoice_id}
    today = today_mtl()
    unavailable = _interest_unavailable(current, today)
    if unavailable:
        return _back_to_detail(
            invoice_id, erreur=" ".join(dict.fromkeys([*errors, unavailable])))
    return _render_interest_form(
        current,
        {"id": invoice_id, "etag": etag, "notice_date": notice_date_raw, "reason": reason},
        today=today,
        errors=errors,
        conflict=conflict,
    )


@invoices_bp.route("/<invoice_id>/interets/<event_id>/annulation", methods=["POST"])
@login_required
def invoice_interest_reversal(invoice_id: str, event_id: str) -> str:
    """« Annuler l'avis d'intérêts » — cancel one standing avis d'intérêts."""
    expected = edit_conflict.submitted_etag()
    report, errors = reverse_interest_charge(
        invoice_id, event_id, expected_etag=expected,
        reason=request.form.get("reason", ""))
    if errors:
        return _back_to_detail(invoice_id, erreur=" ".join(errors))
    target_id = str(report["interest_charge"].get("reverses_id") or "")
    number = next(
        (str(e.get("interest_notice_number") or "")
         for e in (report["invoice"].get("interest_charges") or [])
         if isinstance(e, dict) and e.get("id") == target_id),
        "",
    )
    return _back_to_detail(
        invoice_id,
        message=f"Avis d'intérêts {number} annulé.")


@invoices_bp.route("/<invoice_id>/delete", methods=["POST"])
@login_required
def invoice_delete(invoice_id: str) -> str:
    """Delete a cancelled invoice."""
    return_to = safe_internal_redirect(request.form.get("return_to"), "")
    existing, _ = get_invoice_with_items(invoice_id)
    success, error = delete_invoice(invoice_id)

    if success:
        # Append-only deletion trail (only annulée invoices reach here).
        record_deletion(
            "invoice", invoice_id,
            dossier_id=(existing or {}).get("dossier_id", ""),
            title=(existing or {}).get("invoice_number", ""),
            status=(existing or {}).get("status", ""),
        )

    if not success:
        # Rule 8: full-page action button bounces refusal back to detail banner.
        return _back_to_detail(invoice_id, erreur=error)

    return redirect_after_post(return_to or url_for("invoices.invoice_list"))


# ── Export ───────────────────────────────────────────────────────────────


_EXPORT_COLUMNS_CSV = [
    ("invoice_number", "N° facture"),
    ("date", "Date"),
    ("dossier_file_number", "Dossier"),
    ("client_name", "Client"),
    ("subtotal", "Sous-total"),
    ("gst_amount", "TPS"),
    ("qst_amount", "TVQ"),
    ("total", "Total"),
    # Standing written-off total (taxes included, via invoice.written_off_of).
    ("written_off", "Radié"),
    ("status", "Statut"),
]

#: The CSV's « Radié » cell for an invoice whose write-offs cannot be read
#: (``invoice.WriteOffsUnreadable``) — the invoice list's own word.
_CSV_UNREADABLE = "illisible"

# The PDF export is the « Journal des honoraires » (utils/journal_pdf.py),
# which owns its own fourteen columns — no generic column list here.


def _export_filters() -> tuple[str, str, "datetime | None", "datetime | None"]:
    """The list filters an export must honour: (status, dossier_id, from, to)."""
    return (
        request.args.get("status", ""),
        request.args.get("dossier_id", "").strip(),
        _parse_date(request.args.get("date_from", "")),
        _parse_date(request.args.get("date_to", "")),
    )


def _filtered_invoices() -> list[dict]:
    status_filter, dossier_id, date_from, date_to = _export_filters()
    return list_invoices(
        status_filter=status_filter or None,
        dossier_id=dossier_id or None,
        date_from=date_from,
        date_to=date_to,
    )


def _csv_written_off(invoice: dict):
    """The CSV's « Radié » cell: what stands written off, in cents — or
    :data:`_CSV_UNREADABLE` when the write-off events cannot be read: never
    a 0, and never a failed export over one invoice."""
    try:
        return written_off_of(invoice)
    except WriteOffsUnreadable:
        return _CSV_UNREADABLE


def _get_export_invoices() -> list[dict]:
    """Fetch and pre-process invoices for export, respecting current filters."""
    from utils.export_csv import prepare_export_rows

    rows = prepare_export_rows(
        _filtered_invoices(), label_maps={"status": STATUS_LABELS}
    )
    return [{**row, "written_off": _csv_written_off(row)} for row in rows]


def _journal_rows(invoices: list[dict]) -> list[dict]:
    """Build one « Journal des honoraires » row per invoice (amounts in cents; raises on unreadable write-offs)."""
    rows: list[dict] = []
    for inv in invoices:
        # Fee-only invoice: the split is (0, 0) by construction
        # (expense_split only carves the non-taxable part out of the stored
        # subtotal_expenses), so the subcollection read would be pure waste
        # on the most common row.
        if int(inv.get("subtotal_expenses") or 0) == 0:
            debours_tx, debours_ntx = 0, 0
        else:
            items = list_line_items(inv.get("id", ""))
            debours_tx, debours_ntx = expense_split(inv, items)
        date = inv.get("date")
        rows.append({
            "date": date.strftime("%Y-%m-%d")
            if date and hasattr(date, "strftime") else "",
            "reference": inv.get("dossier_file_number", ""),
            "client": inv.get("client_name", ""),
            "numero": inv.get("invoice_number", ""),
            "honoraires": int(inv.get("subtotal_fees") or 0),
            "debours_tx": debours_tx,
            "debours_ntx": debours_ntx,
            "sous_total": int(inv.get("subtotal") or 0),
            "tps": int(inv.get("gst_amount") or 0),
            "tvq": int(inv.get("qst_amount") or 0),
            "total": int(inv.get("total") or 0),
            "recu": int(inv.get("amount_paid") or 0),
            "radie": written_off_of(inv),
            "solde": balance_of(inv),
            "annulee": inv.get("status") == "annulée",
        })
    return rows


def _journal_subtitle() -> str:
    """The active filters, spelled out — a journal must say what it covers."""
    status_filter, dossier_id, date_from, date_to = _export_filters()
    parts: list[str] = []
    if date_from and date_to:
        parts.append(
            f"Période du {date_from.strftime('%Y-%m-%d')} "
            f"au {date_to.strftime('%Y-%m-%d')}"
        )
    elif date_from:
        parts.append(f"À compter du {date_from.strftime('%Y-%m-%d')}")
    elif date_to:
        parts.append(f"Jusqu'au {date_to.strftime('%Y-%m-%d')}")
    else:
        parts.append("Toutes les factures")
    if status_filter:
        parts.append(f"Statut : {STATUS_LABELS.get(status_filter, status_filter)}")
    if dossier_id:
        parts.append("Un seul dossier")
    return " · ".join(parts)


@invoices_bp.route("/export/csv")
@login_required
def export_csv_route() -> Response:
    """Export invoices as CSV."""
    from utils.export_csv import export_csv

    rows = _get_export_invoices()
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return export_csv(
        rows=rows,
        columns=_EXPORT_COLUMNS_CSV,
        filename=f"factures_{date_str}.csv",
        cents_fields=["subtotal", "gst_amount", "qst_amount", "total",
                      "written_off"],
    )


@invoices_bp.route("/export/pdf")
@login_required
def export_pdf_route() -> Response:
    """Export the « Journal des honoraires » (Barreau model, legal landscape)."""
    from utils.journal_pdf import build_journal_pdf

    invoices = _filtered_invoices()
    # Chronological: a journal reads oldest first, where the screen list
    # reads newest first.
    invoices.sort(
        key=lambda i: i.get("date") or datetime.min.replace(tzinfo=timezone.utc)
    )
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return build_journal_pdf(
        _journal_rows(invoices),
        subtitle=_journal_subtitle(),
        filename=f"journal-honoraires_{date_str}.pdf",
    )
