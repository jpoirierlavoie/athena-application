"""Administration accounting routes — « comptabilité d'administration ».

Firm-side sibling of routes/trust.py: journal with read-time running balances,
entry create/edit/delete (editable until reconciliation lock), reversals, card
and inter-account transfers, direct-to-GCS receipts (32 MB platform cap),
reconciliations, and CSV/PDF exports. All @login_required; French UI.
"""

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Optional

from firebase_admin import storage
from flask import (
    Blueprint,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from markupsafe import escape
from werkzeug.utils import secure_filename

from auth import login_required
from config import Config
from models import admin_ledger as al
from models import releve_conciliation as rc
from models.admin_ledger import (
    ACCOUNT_STATUS_LABELS,
    ACCOUNT_TYPE_LABELS,
    ADMIN_CATEGORY_LABELS,
    ADMIN_EXPENSE_CATEGORIES,
    BALANCE_LABELS,
    DIRECTION_LABELS,
    KIND_LABELS,
    MAX_RECEIPT_SIZE,
    METHOD_LABELS,
    RECEIPT_EXTENSIONS,
    RECEIPT_MIME_TYPES,
    RECEIPT_SIZE_REFUSED_FR,
    RECEIPT_TYPE_REFUSED_FR,
    RECONCILIATION_STATUS_LABELS,
    TX_STATUS_LABELS,
    VALID_ACCOUNT_TYPES,
    VALID_KINDS,
    VALID_METHODS,
    VALID_TX_STATUSES,
    direction_labels_for,
)
from utils.receipts import RECEIPT_ACCEPT, RECEIPT_HINT_FR
from models.audit_event import record_deletion
from services import comptabilite
from services import pieces_justificatives
from models.document import (
    build_attachment_disposition,
    is_canonical_uuid4,
    sign_blob_url,
)
from models.dossier import get_dossier
from pagination import paginate
from security import safe_internal_redirect
from utils.deadlines import today_mtl
from utils.format_fr import format_cents_fr, parse_cents_or_none
from utils.logging_setup import (
    log_admin_ledger_event,
    log_unexpected,
    sanitize_log_value,
)
from utils import contreparties as cp
from utils import storage_identity
from routes import _releve_conciliation as releve_routes
from routes import edit_conflict
from routes._helpers import (
    counterparty_suggestions,
    dossier_search_fragment,
    is_htmx,
    no_counterparty_suggestions,
    standard_dossier_row,
    types_ecritures_url,
    parse_date_input,
    redirect_after_post,
)

logger = logging.getLogger(__name__)

admin_bp = Blueprint("admin_ledger", __name__, url_prefix="/administration")

# Direction is derived by the model from kind; `sens_virement` selects the stored
# transfer kind (`virement_interne_sortant` / `_entrant`).
_SENS_REQUIS = "Indiquez le sens du virement interne : sortant ou entrant."

# ── Helpers ────────────────────────────────────────────────────────────────


_is_htmx = is_htmx


_parse_date = parse_date_input


# Returns None when blank/invalid so missing amounts never coalesce to 0.
_parse_cents = parse_cents_or_none

# Grouped stored kinds for the journal Type filter.
_KIND_FILTER_GROUPS = al.kinds_by_family(VALID_KINDS)


def _labels() -> dict:
    return {
        "kind_labels": KIND_LABELS,
        "method_labels": METHOD_LABELS,
        "direction_labels": DIRECTION_LABELS,
        "category_labels": ADMIN_CATEGORY_LABELS,
        "transfer_purpose_labels": al.TRANSFER_PURPOSE_LABELS,
        "tx_status_labels": TX_STATUS_LABELS,
        "account_type_labels": ACCOUNT_TYPE_LABELS,
        "account_status_labels": ACCOUNT_STATUS_LABELS,
        "balance_labels": BALANCE_LABELS,
        "reconciliation_status_labels": RECONCILIATION_STATUS_LABELS,
        "valid_kinds": VALID_KINDS,
        "kind_filter_groups": _KIND_FILTER_GROUPS,
        "valid_methods": VALID_METHODS,
        "valid_categories": ADMIN_EXPENSE_CATEGORIES,
        "valid_tx_statuses": VALID_TX_STATUSES,
        "valid_account_types": VALID_ACCOUNT_TYPES,
        "direction_labels_for": direction_labels_for,
        # Rule 5: Montréal today avoids post-20:00 UTC future-date refusals.
        "today": today_mtl().strftime("%Y-%m-%d"),
    }


def _account_header(account: dict) -> dict:
    """Journal/account header: display balance, en circulation / en transit,
    last reconciliation + overdue badge."""
    account_id = account["id"]
    outstanding = al.list_outstanding(account_id)
    in_transit = al.list_in_transit(account_id)
    completed = [
        r for r in al.list_reconciliations(account_id) if r.get("status") == "complétée"
    ]
    last_date = max(
        (al._as_utc(r.get("period_end")) for r in completed), default=None
    )
    account_type = account.get("account_type", "")
    return {
        "display_balance": al.display_balance(
            account_type, int(account.get("ledger_balance", 0))
        ),
        "balance_label": BALANCE_LABELS.get(account_type, "Solde"),
        "outstanding_count": len(outstanding),
        "outstanding_total": sum(int(e.get("amount", 0)) for e in outstanding),
        "in_transit_count": len(in_transit),
        "in_transit_total": sum(int(e.get("amount", 0)) for e in in_transit),
        "last_reconciliation_date": last_date,
        "reconciliation_overdue": (
            False if account.get("status") == "fermé"
            else al._reconciliation_overdue(
                last_date, account_floor=account.get("created_at")
            )
        ),
    }


def _factures_impayees() -> list[dict]:
    """Return unpaid issued invoices (no standing radiation) for picker prefill (fail-open)."""
    from models.invoice import balance_of, list_invoices, standing_write_offs

    out = []
    try:
        for status in ("envoyée", "en_retard"):
            for inv in list_invoices(status_filter=status):
                if standing_write_offs(inv):
                    continue
                solde = balance_of(inv)
                if solde <= 0:
                    continue
                out.append({
                    "id": inv.get("id", ""),
                    "invoice_number": inv.get("invoice_number", ""),
                    "dossier": inv.get("dossier_file_number", ""),
                    "client": inv.get("client_name", "") or "",
                    "solde_cents": solde,
                    "solde_fmt": format_cents_fr(solde),
                })
    except Exception:
        logger.warning("admin: unpaid-invoice list failed")
        return []
    out.sort(key=lambda r: r["invoice_number"])
    return out


# ── Autocomplete (HTMX) ────────────────────────────────────────────────────


@admin_bp.route("/dossier-search")
@login_required
def dossier_search() -> str:
    if request.args.get("clients"):
        def _row(d: dict) -> str:
            clients = [
                {"id": c.get("id", ""), "name": c.get("name", "")}
                for c in d.get("clients", [])
            ]
            extra = (
                f' data-clients="{escape(json.dumps(clients, ensure_ascii=False))}"'
            )
            return standard_dossier_row(d, extra_attrs=extra)

        return dossier_search_fragment(request.args.get("q", ""), _row)
    return dossier_search_fragment(request.args.get("q", ""))


@admin_bp.route("/counterparty-suggest")
@login_required
def counterparty_suggest():
    """Return counterparty suggestions for the selected kind, dossier, and invoice."""
    kind = request.args.get("kind", "")
    entry_type = al.form_entry_type(kind)
    if entry_type is None or not entry_type.sources:
        return no_counterparty_suggestions()
    return counterparty_suggestions(
        "admin", kind, entry_type.sources, request.args.get("counterparty", ""),
        dossier_id=request.args.get("dossier_id", "").strip(),
        invoice_id=request.args.get("invoice_id", "").strip())


# ── Journal ────────────────────────────────────────────────────────────────


ALL_ACCOUNTS_FILTER = "tous"


def _combined_sort_key(tx: dict) -> tuple:
    d = al._as_utc(tx.get("date")) or datetime.min.replace(tzinfo=timezone.utc)
    return (d, int(tx.get("sequence") or 0), tx.get("account_id", ""), tx.get("id", ""))


@admin_bp.route("/")
@login_required
def journal():
    accounts = al.list_accounts()
    if not accounts:
        return render_template("administration/list.html", accounts=[], account=None,
                               rows=[], header=None, account_headers=[],
                               is_all_accounts=False, read_error=False,
                               filters={}, opening=None, truncated=False,
                               show_solde=False, pagination=None, **_labels())

    raw_account_id = (request.args.get("account_id") or accounts[0]["id"]).strip()
    is_all_accounts = raw_account_id == ALL_ACCOUNTS_FILTER
    account = None
    if is_all_accounts:
        account_id = ALL_ACCOUNTS_FILTER
    else:
        account = next((a for a in accounts if a["id"] == raw_account_id), accounts[0])
        account_id = account["id"]

    status = request.args.get("status") or None
    kind = request.args.get("kind") or None
    category = request.args.get("category") or None
    date_from = _parse_date(request.args.get("date_from", ""))
    date_to = _parse_date(request.args.get("date_to", ""))
    if status not in VALID_TX_STATUSES:
        status = None
    if kind not in VALID_KINDS:
        kind = None
    if category not in ADMIN_EXPENSE_CATEGORIES:
        category = None

    read_error = False
    if is_all_accounts:
        rows = []
        truncated = False
        for a in accounts:
            try:
                part, part_trunc = al.list_register(a["id"], date_from, date_to)
            except Exception:
                log_unexpected("admin combined register read failed",
                               account_id=a["id"])
                read_error = True
                break
            truncated = truncated or part_trunc
            for r in part:
                r["_account_name"] = a.get("name", "")
            rows.extend(part)
        if read_error:
            rows = []
        else:
            rows.sort(key=_combined_sort_key)
    else:
        rows, truncated = al.list_register(account_id, date_from, date_to)

    if status:
        rows = [r for r in rows if r.get("status") == status]
    if kind:
        rows = [r for r in rows if r.get("kind") == kind]
    if category:
        rows = [r for r in rows if r.get("category") == category]

    # Show Solde only for a single unfiltered, untruncated account.
    show_solde = (
        not is_all_accounts
        and not (status or kind or category)
        and not truncated
    )
    opening = None
    if show_solde:
        try:
            if date_from is not None:
                opening_cents, had_prior = al.opening_ledger_balance(account_id, date_from)
            else:
                opening_cents, had_prior = 0, False
            opening = {"cents": opening_cents, "had_prior": had_prior}
            balances = al.running_balances(rows, opening=opening_cents)
            for r, b in zip(rows, balances):
                r["_solde"] = b
        except Exception:
            log_unexpected("admin journal balance computation failed")
            show_solde = False
            opening = None

    # Compute running balances chronologically on the full period before reversing/paging.
    rows.reverse()
    rows, pagination = paginate(rows, request.args.get("page", 1, type=int))
    pagination["url"] = url_for("admin_ledger.journal")
    pagination["target"] = "#admin-rows"
    pagination["extra_vals"] = {"account_id": account_id}

    header = None if is_all_accounts else _account_header(account)
    account_headers = (
        [{"account": a, "header": _account_header(a)} for a in accounts]
        if is_all_accounts else []
    )
    ctx = dict(
        accounts=accounts, account=account, rows=rows, header=header,
        account_headers=account_headers, is_all_accounts=is_all_accounts,
        read_error=read_error,
        opening=opening, truncated=truncated, show_solde=show_solde,
        pagination=pagination,
        filters={"status": status or "", "kind": kind or "", "category": category or "",
                 "date_from": request.args.get("date_from", ""),
                 "date_to": request.args.get("date_to", ""), "account_id": account_id},
        **_labels(),
    )
    if _is_htmx():
        return render_template("administration/_transaction_rows.html", **ctx)
    return render_template("administration/list.html", **ctx)


# ── Entry create / edit / delete ───────────────────────────────────────────


def _entry_form_data() -> dict:
    """Extract entry fields, clearing non-applicable dossier/category keys and
    passing `supplier_invoice_ref` by presence only for `SUPPLIER_REF_KINDS`."""
    f = request.form
    kind = f.get("kind", "").strip()
    if kind == al.INTERNAL_TRANSFER_FORM_KIND:
        kind = al.INTERNAL_TRANSFER_KIND_BY_SENS.get(
            f.get("sens_virement", "").strip(), kind)
    data = {
        "account_id": f.get("account_id", "").strip(),
        "kind": kind,
        "amount": _parse_cents(f.get("amount", "")),
        "method": f.get("method", "").strip(),
        "counterparty": f.get("counterparty", "").strip(),
        "category": f.get("category", "").strip(),
        "net_amount": _parse_cents(f.get("net_amount", "")),
        "gst_amount": _parse_cents(f.get("gst_amount", "")),
        "qst_amount": _parse_cents(f.get("qst_amount", "")),
        "invoice_id": f.get("invoice_id", "").strip(),
        "dossier_id": f.get("dossier_id", "").strip() or None,
        "reference": f.get("reference", "").strip(),
        "description": f.get("description", "").strip(),
        "date": _parse_date(f.get("date", "")),
        "transfer_purpose": f.get("transfer_purpose", "").strip(),
    }
    if kind in al.SUPPLIER_REF_KINDS and "supplier_invoice_ref" in f:
        data["supplier_invoice_ref"] = f.get("supplier_invoice_ref", "").strip()
    if kind in al.NON_RESULT_KINDS:
        data.update(category="", net_amount=None, gst_amount=None,
                    qst_amount=None, invoice_id="")
        if kind in al.NO_DOSSIER_KINDS:
            data["dossier_id"] = None
    if kind != al.TRANSFER_PURPOSE_KIND:
        data["transfer_purpose"] = ""
    return data


def _refuse_sens_requis(account_id: str, tx_id: str = "") -> list[str]:
    """Log and refuse an internal transfer posted without a valid sens."""
    log_admin_ledger_event(
        "admin_transaction_refused", "refused",
        transaction_id=tx_id or None,
        account_id=sanitize_log_value(account_id) if account_id else None,
        reason="sens_requis",
    )
    return [_SENS_REQUIS]


def _kind_choices(mode: str, stored_kind: str) -> tuple[list, list]:
    """Return valid `(value, label)` kind and sens choices from model transitions."""
    sens_order = list(al.INTERNAL_TRANSFER_KIND_BY_SENS)
    if mode == "edit":
        kinds: list[str] = []
        sens: list[str] = []
        for kind in (stored_kind,) + tuple(al.KIND_MOVES.get(stored_kind, ())):
            value, kind_sens = al.form_kind(kind)
            if value and value not in kinds:
                kinds.append(value)
            if kind_sens and kind_sens not in sens:
                sens.append(kind_sens)
        known = list(al.FORM_KINDS)
        kinds.sort(key=lambda k: known.index(k) if k in known else len(known))
        sens.sort(key=sens_order.index)
    else:
        kinds, sens = list(al.FORM_KINDS), sens_order
    return (
        [(k, al.INTERNAL_TRANSFER_FORM_LABEL if k == al.INTERNAL_TRANSFER_FORM_KIND
          else KIND_LABELS.get(k, k)) for k in kinds],
        [(s, al.INTERNAL_TRANSFER_SENS_LABELS[s]) for s in sens],
    )


def _counterparty_profiles(prefill_on: bool) -> dict:
    """Return counterparty labels, placeholders, and create-mode prefills per form kind."""
    values: dict = {}
    if prefill_on:
        values = {cp.PREFILL_TAX_AUTHORITY: cp.TAX_AUTHORITIES[0],
                  cp.PREFILL_LAWYER: comptabilite.nom_avocat()}
    profiles = {}
    for value in al.FORM_KINDS:
        entry_type = al.form_entry_type(value)
        profiles[value] = {
            "payee_label": entry_type.payee_label,
            "placeholder": entry_type.placeholder,
            "prefill": values.get(entry_type.prefill, ""),
            "from_invoice": (prefill_on
                             and entry_type.prefill == cp.PREFILL_INVOICE_CLIENT),
        }
    return profiles


def _form_context(entry, errors: list[str], mode: str = "create",
                  conflict=None, *, stored_kind: str = "",
                  account_id: Optional[str] = None) -> dict:
    """Build entry form context; apply counterparty prefill only on clean creates."""
    dossier = None
    if entry and entry.get("dossier_id"):
        dossier = get_dossier(entry["dossier_id"])
    if mode == "edit" and not stored_kind:
        stored_kind = (entry or {}).get("kind") or ""
    kind_choices, sens_choices = _kind_choices(mode, stored_kind)
    kind_value, sens_value = al.form_kind((entry or {}).get("kind") or "")
    if kind_value not in {value for value, _label in kind_choices}:
        kind_value, sens_value = (al.form_kind(stored_kind) if mode == "edit"
                                  else (kind_choices[0][0], ""))
    sens_values = [value for value, _label in sens_choices]
    if sens_value not in sens_values:
        sens_value = ""
    if not sens_value and len(sens_values) == 1:
        sens_value = sens_values[0]
    prefill_on = (mode == "create" and not errors
                  and not str((entry or {}).get("counterparty") or "").strip())
    profiles = _counterparty_profiles(prefill_on)
    choice_labels = dict(kind_choices)
    kind_groups = [(family, [(value, choice_labels[value]) for value in values])
                   for family, values in al.kinds_by_family(list(choice_labels))]
    initial = profiles.get(kind_value, {})
    active_accounts = al.list_accounts(status="actif")
    entry_account_id = (entry or {}).get("account_id") or ""
    if mode == "edit" or entry_account_id:
        selected_account_id = entry_account_id
    elif account_id and any(a["id"] == account_id for a in active_accounts):
        selected_account_id = account_id
    else:
        # Default to first active « opérations » account rather than a credit card.
        selected_account_id = next(
            (a["id"] for a in active_accounts if a.get("account_type") == "opérations"),
            active_accounts[0]["id"] if active_accounts else "",
        )
    selected_acc = next(
        (a for a in active_accounts if a["id"] == selected_account_id), None
    )
    default_method = (
        "carte"
        if selected_acc and selected_acc.get("account_type") == "carte_crédit"
        else "virement"
    )
    selected_method = (entry or {}).get("method") or default_method
    return dict(
        accounts=active_accounts, entry=entry, dossier=dossier,
        selected_account_id=selected_account_id,
        selected_method=selected_method,
        mode=mode, errors=errors, conflict=conflict,
        factures=_factures_impayees() if mode == "create" else [],
        kind_choices=kind_choices, kind_groups=kind_groups,
        sens_choices=sens_choices,
        form_kind_value=kind_value, form_sens_value=sens_value,
        entry_types={"prefill_on": prefill_on, "kinds": profiles,
                     "payee_label_fallback": al.PAYEE_LABEL_FALLBACK},
        counterparty_label=initial.get("payee_label") or al.PAYEE_LABEL_FALLBACK,
        counterparty_placeholder=initial.get("placeholder", ""),
        supplier_ref_kinds=list(al.SUPPLIER_REF_KINDS),
        types_url=types_ecritures_url(),
        no_dossier_kinds=list(al.NO_DOSSIER_KINDS),
        sales_tax_kinds=list(al.SALES_TAX_KINDS),
        advance_kinds=list(al.ADVANCE_KINDS),
        category_kinds=list(al.CATEGORY_KINDS),
        refund_kinds=list(al.REFUND_KINDS),
        transfer_purpose_choices=[(p, al.TRANSFER_PURPOSE_LABELS[p])
                                  for p in ("",) + al.TRANSFER_PURPOSES],
        form_transfer_purpose=(entry or {}).get("transfer_purpose") or "",
        receipt_accept=RECEIPT_ACCEPT,
        receipt_hint=RECEIPT_HINT_FR,
        staged_receipt_objet=(
            request.form.get("staged_receipt_objet", "").strip()
            if request.method == "POST" else ""
        ),
        staged_receipt_name=(
            request.form.get("staged_receipt_name", "").strip()
            or (
                request.form.get("staged_receipt_objet", "").strip().rsplit("/", 1)[-1]
                if "/" in request.form.get("staged_receipt_objet", "").strip()
                else ""
            )
            if request.method == "POST" else ""
        ),
        **_labels(),
    )


@admin_bp.route("/nouvelle")
@login_required
def entry_new():
    account_id = request.args.get("account_id", "").strip() or None
    return render_template(
        "administration/form.html", **_form_context(None, [], account_id=account_id),
    )


@admin_bp.route("/", methods=["POST"])
@login_required
def entry_create():
    data = _entry_form_data()
    staged_objet = request.form.get("staged_receipt_objet", "").strip()
    staged_name = (
        request.form.get("staged_receipt_name", "").strip()
        or (staged_objet.rsplit("/", 1)[-1] if "/" in staged_objet else "recu")
    )
    if data["kind"] == al.INTERNAL_TRANSFER_FORM_KIND:
        return render_template(
            "administration/form.html",
            **_form_context(data, _refuse_sens_requis(data["account_id"])),
        ), 400
    # Atomic commit: cleared state and invoice payment succeed or fail together.
    cleared_date = data.get("date") if request.form.get("deja_compensee") == "1" else None
    report = comptabilite.enregistrer_ecriture_administration(
        data, cleared_date=cleared_date,
    )
    if report["errors"]:
        return render_template(
            "administration/form.html", **_form_context(data, report["errors"]),
        ), 400
    tx_id = report["entry"]["id"]
    if staged_objet:
        try:
            user_id = storage_identity.request_uid()
        except storage_identity.StorageIdentityUnavailable:
            return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id,
                                    avertissement="recu_joint"))
        seg_uuid = _staged_receipt_uuid(staged_objet, user_id)
        if not seg_uuid:
            return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id,
                                    avertissement="recu_joint"))
        safe = secure_filename("".join(ch for ch in staged_name if ch.isprintable())) or "recu"
        dest_path = f"users/{user_id}/administration/{tx_id}/{seg_uuid}/{safe}"
        updated, err_msg, _code = _copy_and_attach_staged_receipt(
            tx_id, staged_objet, staged_name, dest_path, user_id,
        )
        if err_msg or updated is None:
            return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id,
                                    avertissement="recu_joint"))
        avert = _maybe_verser_recu_au_dossier(tx_id, updated, user_id, seg_uuid)
        if avert:
            return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id,
                                    avertissement=avert))
    return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id))


@admin_bp.route("/<tx_id>")
@login_required
def entry_detail(tx_id: str):
    entry = al.get_transaction(tx_id)
    if not entry:
        return render_template("errors/404.html"), 404
    account = al.get_account(entry.get("account_id"))
    reversal = al.get_transaction(entry["reversed_by_id"]) if entry.get("reversed_by_id") else None
    reverses = al.get_transaction(entry["reverses_id"]) if entry.get("reverses_id") else None
    other_leg = (
        al.get_transaction(entry["related_transaction_id"])
        if entry.get("related_transaction_id") else None
    )
    invoice = None
    if entry.get("invoice_id"):
        from models.invoice import balance_of, get_invoice

        invoice = get_invoice(entry["invoice_id"])
        if invoice is not None:
            invoice["_balance"] = balance_of(invoice)
    lock_reason = al._entry_lock_reason(
        entry, al.get_lock_floor(entry.get("account_id", ""))
    )
    # Mint copy document_id once per render so double-submits remain idempotent.
    admissible = pieces_justificatives.admissible(entry)
    copies = pieces_justificatives.etat_des_copies(entry)
    dossier_introuvable = bool(
        admissible and copies is not None and not copies["courante"]
        and pieces_justificatives.dossier_introuvable(entry)
    )
    return render_template(
        "administration/detail.html", entry=entry, account=account,
        reversal=reversal, reverses=reverses, other_leg=other_leg,
        invoice=invoice, lock_reason=lock_reason,
        payee_label=al.payee_label_of(entry, reverses),
        show_split=al.shows_split(entry, reverses),
        avertissement=request.args.get("avertissement", ""),
        copie_admissible=admissible, copies=copies,
        copie_dossier_introuvable=dossier_introuvable,
        copie_document_id=str(uuid.uuid4()),
        receipt_accept=RECEIPT_ACCEPT, receipt_hint=RECEIPT_HINT_FR,
        **_labels(),
    )


@admin_bp.route("/<tx_id>/modifier", methods=["GET", "POST"])
@login_required
def entry_edit(tx_id: str):
    entry = al.get_transaction(tx_id)
    if not entry:
        return render_template("errors/404.html"), 404
    lock_reason = al._entry_lock_reason(
        entry, al.get_lock_floor(entry.get("account_id", ""))
    )
    if request.method == "GET":
        if lock_reason:
            return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id))
        return render_template(
            "administration/form.html", **_form_context(entry, [], mode="edit"),
        )
    # Concurrency etag check (Rule 7).
    expected = edit_conflict.submitted_etag()
    data = _entry_form_data()
    data.pop("account_id", None)  # immutable on edit
    data.pop("invoice_id", None)  # linkage is create-only
    if data["kind"] == al.INTERNAL_TRANSFER_FORM_KIND:
        errors = _refuse_sens_requis(entry.get("account_id") or "", tx_id)
    else:
        errors = comptabilite.modifier_ecriture_administration(
            tx_id, data, expected_etag=expected,
        )["errors"]
    if not errors:
        return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id))

    stale, _others = edit_conflict.split_stale(errors)
    current = None
    if stale:
        current = al.get_transaction(tx_id)
        if current is not None and _lock_reason_now(current):
            return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id,
                                    avertissement="verrouillee"))
    errors, conflict, etag = edit_conflict.resolve_refusal(
        errors, submitted=expected, reread=lambda: current,
        compare_url=url_for("admin_ledger.entry_detail", tx_id=tx_id),
    )
    # Stale conflict re-renders current version; validation error keeps submitted etag.
    base = current if (conflict and current) else entry
    merged = {**base, **{k: v for k, v in data.items() if v is not None}}
    merged["etag"] = etag
    context = _form_context(merged, errors, mode="edit", conflict=conflict,
                            stored_kind=base.get("kind") or "")
    return render_template("administration/form.html", **context), (
        200 if conflict else 400)


def _lock_reason_now(entry: dict):
    """Return current lock reason, degrading to structural checks if lock floor fails."""
    try:
        floor = al.get_lock_floor(entry.get("account_id", ""))
    except Exception:
        log_unexpected("admin: lock floor unreadable after a stale edit")
        floor = None
    return al._entry_lock_reason(entry, floor)


@admin_bp.route("/<tx_id>/supprimer", methods=["POST"])
@login_required
def entry_delete(tx_id: str):
    """Delete an unlocked entry (or both legs of a card payment) after strict read."""
    try:
        entry = al.get_transaction_strict(tx_id)
    except Exception as exc:
        log_unexpected("admin entry delete: read failed", exc_info=False,
                       transaction_id=sanitize_log_value(tx_id),
                       error_type=type(exc).__name__)
        return redirect_after_post(url_for(
            "admin_ledger.entry_detail", tx_id=tx_id,
            avertissement="suppression"))
    if entry is None:
        return redirect_after_post(url_for("admin_ledger.journal"))
    if entry.get("kind") == "paiement_carte":
        legs, errors = al.delete_card_payment(tx_id)
        deleted = legs or []
    else:
        doc, errors = al.delete_transaction(tx_id)
        deleted = [doc] if doc else []
    if errors or not deleted:
        return redirect_after_post(url_for(
            "admin_ledger.entry_detail", tx_id=tx_id,
            avertissement="suppression"))
    # Append-only deletion trail (both legs for card payments); receipt blob kept.
    for doc in deleted:
        record_deletion(
            "admin_transaction", doc.get("id", ""),
            dossier_id=doc.get("dossier_id") or "",
            title=f"{KIND_LABELS.get(doc.get('kind', ''), '')} — "
                  f"{doc.get('counterparty', '')}",
            status=doc.get("status", ""),
        )
    return redirect_after_post(url_for(
        "admin_ledger.journal", account_id=deleted[0].get("account_id", "")))


# ── Ventilation (HTMX) ─────────────────────────────────────────────────────


@admin_bp.route("/ventilation")
@login_required
def ventilation():
    """Compute net/TPS/TVQ split from gross amount without JS rounding drift."""
    montant = _parse_cents(request.args.get("amount", ""))
    if montant is None or montant <= 0:
        net, tps, tvq = None, None, None
    else:
        net, tps, tvq = al.extract_taxes_from_gross(montant)
    return render_template(
        "administration/_ventilation_fields.html",
        net_amount=net, gst_amount=tps, qst_amount=tvq,
    )


# ── Clearing / reversal ────────────────────────────────────────────────────


@admin_bp.route("/<tx_id>/compenser", methods=["POST"])
@login_required
def entry_clear(tx_id: str):
    # Rule 5: Montréal today avoids post-20:00 UTC future-date refusal.
    d = today_mtl()
    cleared_date = _parse_date(request.form.get("cleared_date", "")) or datetime(
        d.year, d.month, d.day, tzinfo=timezone.utc
    )
    # Concurrency etag check (Rule 7).
    expected = edit_conflict.submitted_etag()
    report = comptabilite.compenser_administration(
        [tx_id], cleared_date,
        expected_etags=None if expected is None else {tx_id: expected},
    )
    errors = report["errors"]
    params = ({"avertissement": "compensation_modifiee" if report.get("stale")
               else "compensation"} if errors else {})
    return_to = safe_internal_redirect(
        request.form.get("return_to", ""), ""
    )
    if errors or not return_to:
        return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id, **params))
    return redirect(return_to)


@admin_bp.route("/<tx_id>/contrepasser")
@login_required
def entry_reverse_confirm(tx_id: str):
    entry = al.get_transaction(tx_id)
    if not entry:
        return render_template("errors/404.html"), 404
    return render_template(
        "administration/reverse_confirm.html", entry=entry, errors=[], **_labels()
    )


@admin_bp.route("/<tx_id>/contrepasser", methods=["POST"])
@login_required
def entry_reverse(tx_id: str):
    original = al.get_transaction(tx_id)
    if not original:
        return render_template("errors/404.html"), 404
    reason = request.form.get("reason", "").strip()
    reversal_date = _parse_date(request.form.get("reversal_date", ""))
    # Concurrency etag check (Rule 7).
    expected = edit_conflict.submitted_etag()
    report = comptabilite.contrepasser_ecriture_administration(
        tx_id, reason, reversal_date=reversal_date, expected_etag=expected,
    )
    if report["errors"]:
        if report.get("stale"):
            current = al.get_transaction(tx_id) or original
            return render_template(
                "administration/reverse_confirm.html", entry=current,
                errors=[], stale=True, reason=reason, **_labels(),
            )
        return render_template(
            "administration/reverse_confirm.html", entry=original,
            errors=report["errors"], reason=reason, **_labels(),
        ), 400
    return redirect(url_for("admin_ledger.entry_detail", tx_id=report["reversal"]["id"]))


# ── Card payment (two legs) ────────────────────────────────────────────────


@admin_bp.route("/paiement-carte", methods=["GET", "POST"])
@login_required
def card_payment():
    accounts = al.list_accounts(status="actif")
    banks = [a for a in accounts if a.get("account_type") == "opérations"]
    cards = [a for a in accounts if a.get("account_type") == "carte_crédit"]
    if request.method == "GET":
        return render_template(
            "administration/card_payment_form.html", banks=banks, cards=cards,
            errors=[], form={}, **_labels(),
        )
    f = request.form
    report = comptabilite.enregistrer_paiement_carte(
        bank_account_id=f.get("bank_account_id", "").strip(),
        card_account_id=f.get("card_account_id", "").strip(),
        amount=_parse_cents(f.get("amount", "")) or 0,
        date_value=_parse_date(f.get("date", "")),
        method=f.get("method", "virement").strip(),
        reference=f.get("reference", "").strip(),
        description=f.get("description", "").strip(),
    )
    if report["errors"]:
        return render_template(
            "administration/card_payment_form.html", banks=banks, cards=cards,
            errors=report["errors"], form=f.to_dict(), **_labels(),
        ), 400
    return redirect(url_for("admin_ledger.entry_detail", tx_id=report["entry"]["id"]))


@admin_bp.route("/virement", methods=["GET", "POST"])
@login_required
def account_transfer():
    active_accounts = al.list_accounts(status="actif")
    if request.method == "GET":
        return render_template(
            "administration/transfer_form.html",
            active_accounts=active_accounts, errors=[], form={}, **_labels(),
        )
    f = request.form
    report = comptabilite.enregistrer_virement_comptes_admin(
        from_account_id=f.get("from_account_id", "").strip(),
        to_account_id=f.get("to_account_id", "").strip(),
        amount=_parse_cents(f.get("amount", "")) or 0,
        date_value=_parse_date(f.get("date", "")),
        method=f.get("method", "virement").strip(),
        reference=f.get("reference", "").strip(),
        description=f.get("description", "").strip(),
    )
    if report["errors"]:
        return render_template(
            "administration/transfer_form.html",
            active_accounts=active_accounts, errors=report["errors"],
            form=f.to_dict(), **_labels(),
        ), 400
    return redirect(url_for("admin_ledger.entry_detail", tx_id=report["entry"]["id"]))


@admin_bp.route("/virement-fideicommis", methods=["GET", "POST"])
@login_required
def advance_transfer():
    ops_accounts, _ops_ok = comptabilite.comptes_operations_actifs()
    trust_accounts, _trust_ok = comptabilite.comptes_fideicommis_actifs()
    dossier_id = request.form.get("dossier_id", "").strip() if request.method == "POST" else request.args.get("dossier_id", "").strip()
    dossier = get_dossier(dossier_id) if dossier_id else None
    form_clients = dossier.get("clients", []) if dossier else []
    form_dossier_display = (
        f"{dossier.get('file_number', '')} — {dossier.get('title', '')}"
        if dossier else ""
    )
    if request.method == "GET":
        return render_template(
            "administration/advance_transfer_form.html",
            ops_accounts=ops_accounts, trust_accounts=trust_accounts,
            errors=[], form={"dossier_id": dossier_id},
            form_clients=form_clients,
            form_dossier_display=form_dossier_display,
            **_labels(),
        )
    f = request.form
    report = comptabilite.enregistrer_virement_avances(
        admin_account_id=f.get("admin_account_id", "").strip(),
        trust_account_id=f.get("trust_account_id", "").strip(),
        dossier_id=dossier_id,
        client_id=f.get("client_id", "").strip(),
        amount=_parse_cents(f.get("amount", "")) or 0,
        date_value=_parse_date(f.get("date", "")),
        method=f.get("method", "virement").strip(),
        reference=f.get("reference", "").strip(),
        description=f.get("description", "").strip(),
    )
    if report["errors"]:
        return render_template(
            "administration/advance_transfer_form.html",
            ops_accounts=ops_accounts, trust_accounts=trust_accounts,
            errors=report["errors"], form=f.to_dict(),
            form_clients=form_clients,
            form_dossier_display=form_dossier_display,
            **_labels(),
        ), 400
    return redirect(url_for("admin_ledger.entry_detail", tx_id=report["admin_entry"]["id"]))


# ── Receipts (pièce justificative) — direct-to-GCS ─────────────────────────


@admin_bp.route("/api/televersement", methods=["POST"])
@login_required
def api_televersement():
    """Open a resumable GCS session for a receipt (MIME/bytes verified on finalize)."""
    donnees = request.get_json(silent=True) or {}
    nom = str(donnees.get("name") or "")
    try:
        size = int(donnees.get("size"))
    except (TypeError, ValueError):
        size = -1

    ext = "." + nom.rsplit(".", 1)[1].lower() if "." in nom else ""
    if ext not in RECEIPT_EXTENSIONS:
        return jsonify({"erreur": RECEIPT_TYPE_REFUSED_FR}), 422
    if size <= 0 or size > MAX_RECEIPT_SIZE:
        return jsonify({"erreur": RECEIPT_SIZE_REFUSED_FR}), 422

    try:
        user_id = storage_identity.request_uid()
    except storage_identity.StorageIdentityUnavailable as exc:
        return jsonify({"erreur": storage_identity.public_message(exc)}), 503
    printable = "".join(ch for ch in nom if ch.isprintable())
    safe = secure_filename(printable) or "recu"
    objet = f"staging/{user_id}/{uuid.uuid4()}/{safe}"
    # Upstream TLS terminates before gunicorn without ProxyFix; force https in prod.
    scheme = "https" if Config.ENV == "production" else (request.scheme or "http")
    try:
        blob = storage.bucket().blob(objet)
        url = blob.create_resumable_upload_session(
            content_type=RECEIPT_MIME_TYPES[ext], size=size,
            origin=f"{scheme}://{request.host}",
        )
    except Exception:
        logger.exception("admin: resumable-session open failed")
        return jsonify({
            "erreur": "Erreur lors de l'ouverture du téléversement. Réessayez."
        }), 503
    return jsonify({"url": url, "objet": objet})


def _staged_receipt_uuid(objet: str, user_id: str) -> Optional[str]:
    """Return the canonical UUIDv4 segment of a staged receipt path belonging
    to *user_id*, else ``None``."""
    user_id = storage_identity.require_uid(user_id)
    if not objet.startswith(f"staging/{user_id}/"):
        return None
    segments = objet.split("/")
    if (len(segments) != 4 or not segments[3]
            or not is_canonical_uuid4(segments[2])):
        return None
    return segments[2]


def _copy_and_attach_staged_receipt(
    tx_id: str, objet: str, nom: str, dest_path: str, user_id: str,
) -> tuple[Optional[dict], Optional[str], int]:
    """Verify staged bytes, GCS-copy to *dest_path*, attach metadata, and
    consume the staging blob. Returns ``(updated_entry, error_msg, http_status)``."""
    bucket = storage.bucket()
    try:
        blob = bucket.blob(objet)
        blob.reload()
    except Exception as exc:
        logger.error("admin: staging blob reload failed: %s", type(exc).__name__)
        return None, "Fichier téléversé introuvable. Réessayez.", 422

    def _consume_staging():
        try:
            blob.delete()
        except Exception:
            logger.warning("admin: staging cleanup failed")

    ext = "." + nom.rsplit(".", 1)[1].lower() if "." in nom else ""
    if ext not in RECEIPT_EXTENSIONS or int(blob.size or 0) > MAX_RECEIPT_SIZE:
        _consume_staging()
        return None, "Type ou taille de fichier non autorisé.", 422
    try:
        header = blob.download_as_bytes(start=0, end=511)
    except Exception:
        _consume_staging()
        return None, "Lecture du fichier impossible. Réessayez.", 422
    content_type, refus = al.receipt_content_type(nom, int(blob.size or 0), header)
    if content_type is None:
        _consume_staging()
        return None, refus, 422

    try:
        dest = bucket.blob(dest_path)
        token, _, _ = dest.rewrite(blob)
        while token is not None:
            token, _, _ = dest.rewrite(blob, token=token)
        dest.content_type = content_type
        dest.content_disposition = "attachment"
        dest.patch()
    except Exception as exc:
        logger.error("admin: receipt rewrite failed: %s", type(exc).__name__)
        _consume_staging()
        return None, "Erreur lors de la sauvegarde. Réessayez.", 422

    md5 = blob.md5_hash if isinstance(blob.md5_hash, str) else ""
    updated, errors = al.attach_receipt(
        tx_id, dest_path, nom, content_type, int(blob.size or 0), md5=md5,
    )
    _consume_staging()
    if errors or updated is None:
        return None, " ".join(errors) or "Sauvegarde impossible.", 422
    previous = updated.get("_previous_receipt_path")
    if previous and previous != dest_path:
        try:
            bucket.blob(previous).delete()
        except Exception:
            logger.warning("admin: previous receipt cleanup failed")
    return updated, None, 200


def _maybe_verser_recu_au_dossier(
    tx_id: str, updated: dict, user_id: str, document_id: str,
) -> Optional[str]:
    """Auto-copy an admissible dossier-linked dépense receipt into Mandat › Déboursés."""
    if not pieces_justificatives.admissible(updated):
        return None
    try:
        versement = pieces_justificatives.verser_recu_au_dossier(
            tx_id, user_id, document_id=document_id,
        )
    except Exception:
        log_unexpected("admin: receipt copy to dossier failed", transaction_id=tx_id)
        versement = None
    if versement is None or versement.document is None:
        return _versement_code(versement)
    return None


@admin_bp.route("/<tx_id>/api/recu", methods=["POST"])
@login_required
def api_recu(tx_id: str):
    """Verify staged receipt bytes, copy to permanent storage, and consume staging."""
    donnees = request.get_json(silent=True) or {}
    objet = str(donnees.get("objet") or "")
    nom = str(donnees.get("name") or "").strip() or "recu"

    try:
        user_id = storage_identity.request_uid()
    except storage_identity.StorageIdentityUnavailable as exc:
        return jsonify({"erreur": storage_identity.public_message(exc)}), 503
    seg_uuid = _staged_receipt_uuid(objet, user_id)
    if not seg_uuid:
        return jsonify({"erreur": "Requête invalide."}), 400
    entry = al.get_transaction(tx_id)
    if entry is None:
        return jsonify({"erreur": "Écriture introuvable."}), 404

    safe = secure_filename("".join(ch for ch in nom if ch.isprintable())) or "recu"
    # Key by staging UUID so uploads never overwrite prior or connector receipts.
    dest_path = f"users/{user_id}/administration/{tx_id}/{seg_uuid}/{safe}"
    updated, err_msg, status_code = _copy_and_attach_staged_receipt(
        tx_id, objet, nom, dest_path, user_id,
    )
    if err_msg or updated is None:
        return jsonify({"erreur": err_msg}), status_code

    suivant = url_for("admin_ledger.entry_detail", tx_id=tx_id)
    avert = _maybe_verser_recu_au_dossier(tx_id, updated, user_id, seg_uuid)
    if avert:
        suivant = url_for("admin_ledger.entry_detail", tx_id=tx_id,
                          avertissement=avert)
    return jsonify({"ok": True, "suivant": suivant})


# Closed ?avertissement= codes for receipt-to-dossier copy failures.
_VERSEMENT_CODES = {
    pieces_justificatives.REASON_DOSSIER_INTROUVABLE:
        "versement_dossier_introuvable",
    pieces_justificatives.REASON_RECU_MODIFIE: "versement_piece_modifiee",
}


def _versement_code(versement: "pieces_justificatives.Versement | None") -> str:
    """Return closed banner code for an incomplete receipt copy."""
    if versement is None:
        return "versement"
    if versement.code == pieces_justificatives.INADMISSIBLE:
        return "versement_inadmissible"
    if versement.code == pieces_justificatives.INCERTAINE:
        return "versement_incertain"
    return _VERSEMENT_CODES.get(versement.reason, "versement")


@admin_bp.route("/<tx_id>/recu/verser", methods=["POST"])
@login_required
def recu_verser(tx_id: str):
    """Copy entry receipt into its dossier's Mandat › Déboursés folder."""
    entry = al.get_transaction(tx_id)
    if not entry:
        return render_template("errors/404.html"), 404
    if not pieces_justificatives.admissible(entry):
        return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id,
                                avertissement="versement_inadmissible"))
    try:
        user_id = storage_identity.request_uid()
    except storage_identity.StorageIdentityUnavailable:
        return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id,
                                avertissement="versement"))
    document_id = request.form.get("document_id", "")
    if not is_canonical_uuid4(document_id):
        document_id = str(uuid.uuid4())
    try:
        versement = pieces_justificatives.verser_recu_au_dossier(
            tx_id, user_id, document_id=document_id,
        )
    except Exception:
        log_unexpected("admin: receipt copy to dossier failed",
                       transaction_id=tx_id)
        return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id,
                                avertissement="versement"))
    if versement.document is None:
        return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id,
                                avertissement=_versement_code(versement)))
    return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id))


@admin_bp.route("/<tx_id>/recu")
@login_required
def recu(tx_id: str):
    entry = al.get_transaction(tx_id)
    if not entry or not entry.get("receipt_storage_path"):
        return render_template("errors/404.html"), 404
    try:
        blob = storage.bucket().blob(entry["receipt_storage_path"])
        url = sign_blob_url(blob, {
            "response-content-disposition": build_attachment_disposition(
                entry.get("receipt_filename") or "recu"
            ),
            "response-content-type": entry.get("receipt_file_type")
            or "application/octet-stream",
        })
    except Exception:
        log_unexpected("admin: receipt signing failed")
        return redirect(url_for("admin_ledger.entry_detail", tx_id=tx_id,
                                avertissement="recu"))
    return redirect(url)


# ── Accounts ───────────────────────────────────────────────────────────────


@admin_bp.route("/comptes/")
@login_required
def accounts_list():
    return render_template(
        "administration/accounts_list.html",
        snapshot=al.get_firm_admin_snapshot(), **_labels(),
    )


def _account_form_data() -> dict:
    f = request.form
    return {
        "name": f.get("name", "").strip(),
        "account_type": f.get("account_type", "opérations").strip(),
        "institution": f.get("institution", "").strip(),
        "transit": f.get("transit", "").strip(),
        "account_number_last4": f.get("account_number_last4", "").strip(),
        "status": f.get("status", "actif").strip(),
        "notes": f.get("notes", "").strip(),
    }


@admin_bp.route("/comptes/nouveau", methods=["GET", "POST"])
@login_required
def account_new():
    if request.method == "GET":
        return render_template("administration/account_form.html", account=None,
                               errors=[], **_labels())
    account, errors = al.create_account(_account_form_data())
    if errors:
        return render_template(
            "administration/account_form.html", account=request.form.to_dict(),
            errors=errors, **_labels(),
        ), 400
    return redirect(url_for("admin_ledger.account_detail", account_id=account["id"]))


def _avoir_annee_civile(account_id: str) -> dict:
    """Compute year-to-date Montréal owner equity; omit on truncated reads."""
    today = today_mtl()
    jan1 = datetime(today.year, 1, 1, tzinfo=timezone.utc)
    end = datetime(today.year, today.month, today.day, tzinfo=timezone.utc)
    out = {"avoir": None, "avoir_indisponible": False,
           "avoir_period": _journal_period_label(jan1, end)}
    try:
        rows, truncated = al.list_register(account_id, jan1, end)
    except Exception:
        log_unexpected("admin: owner-equity register read failed",
                       account_id=account_id)
        out["avoir_indisponible"] = True
        return out
    if not truncated:
        out["avoir"] = al.owner_equity(rows)
    return out


@admin_bp.route("/comptes/<account_id>")
@login_required
def account_detail(account_id: str):
    account = al.get_account(account_id)
    if not account:
        return render_template("errors/404.html"), 404
    return render_template(
        "administration/account_detail.html", account=account,
        header=_account_header(account),
        reconciliations=al.list_reconciliations(account_id),
        releve_manquant=rc.statement_missing,
        **_avoir_annee_civile(account["id"]), **_labels(),
    )


@admin_bp.route("/comptes/<account_id>/edit", methods=["GET", "POST"])
@login_required
def account_edit(account_id: str):
    account = al.get_account(account_id)
    if not account:
        return render_template("errors/404.html"), 404
    if request.method == "GET":
        return render_template("administration/account_form.html", account=account,
                               errors=[], **_labels())
    updated, errors = al.update_account(account_id, _account_form_data())
    if errors:
        merged = {**account, **request.form.to_dict()}
        return render_template("administration/account_form.html", account=merged,
                               errors=errors, **_labels()), 400
    return redirect(url_for("admin_ledger.account_detail", account_id=account_id))


# ── Reconciliation ─────────────────────────────────────────────────────────


@admin_bp.route("/conciliations/")
@login_required
def reconciliations_list():
    recs = al.list_reconciliations()
    releve = releve_routes.list_filter()
    return render_template(
        "administration/reconciliations_list.html",
        reconciliations=([r for r in recs if rc.statement_missing(r)]
                         if releve == "manquant" else recs),
        accounts={a["id"]: a for a in al.list_accounts()}, **_labels(),
        # Closed code from reconciliation_abandon.
        avertissement=request.args.get("avertissement", ""),
        releve_filtre=releve, releves_manquants=releve_routes.missing_count(recs),
        releve_manquant=rc.statement_missing,
    )


@admin_bp.route("/conciliations/nouvelle", methods=["GET", "POST"])
@login_required
def reconciliation_new():
    accounts = al.list_accounts(status="actif")
    if request.method == "GET":
        prefill = {"account_id": request.args.get("account_id", "")}
        return render_template("administration/reconciliation_form.html",
                               accounts=accounts, errors=[], form=prefill, **_labels())
    f = request.form
    statement_cents = _parse_cents(f.get("statement_balance", ""))
    if statement_cents is None:
        rec, errors = None, ["Le solde du relevé est requis."]
    else:
        rec, errors = al.create_reconciliation(
            account_id=f.get("account_id", "").strip(),
            period_end=_parse_date(f.get("period_end", "")),
            statement_balance=statement_cents,
        )
    if errors:
        return render_template(
            "administration/reconciliation_form.html", accounts=accounts,
            errors=errors, form=f.to_dict(), **_labels(),
        ), 400
    return redirect(url_for("admin_ledger.reconciliation_worksheet", rec_id=rec["id"]))


def _worksheet_context(rec: dict) -> dict:
    """Build reconciliation worksheet context using model's as-of calculation."""
    account = al.get_account(rec["account_id"])
    return {
        "rec": rec,
        "account": account,
        "releve": releve_routes.worksheet_view(rc.ADMIN, rec),
        "statement_ledger": al.statement_to_ledger(
            (account or {}).get("account_type", ""),
            int(rec.get("statement_balance", 0)),
        ),
        **al.reconciliation_as_of_context(rec["account_id"], rec["period_end"]),
    }


@admin_bp.route("/conciliations/<rec_id>")
@login_required
def reconciliation_worksheet(rec_id: str):
    rec = al.get_reconciliation(rec_id)
    if not rec:
        return render_template("errors/404.html"), 404
    return render_template(
        "administration/reconciliation_worksheet.html",
        **_worksheet_context(rec), **_labels(),
    )


@admin_bp.route("/conciliations/<rec_id>/completer", methods=["POST"])
@login_required
def reconciliation_complete(rec_id: str):
    cleared_ids = request.form.getlist("cleared_tx_ids")
    rec, errors = al.complete_reconciliation(rec_id, cleared_ids)
    if errors:
        current = al.get_reconciliation(rec_id)
        if not current:
            return render_template("errors/404.html"), 404
        return render_template(
            "administration/reconciliation_worksheet.html",
            **_worksheet_context(current), errors=errors, **_labels(),
        ), 400
    return redirect(url_for("admin_ledger.reconciliation_worksheet", rec_id=rec_id))


@admin_bp.route("/conciliations/<rec_id>/abandonner", methods=["POST"])
@login_required
def reconciliation_abandon(rec_id: str):
    """Abandon a draft reconciliation; redirect refusals/deletes via Rule 8."""
    ok, errors = al.delete_reconciliation(rec_id)
    if errors:
        current = al.get_reconciliation(rec_id)
        if not current:
            return redirect_after_post(url_for(
                "admin_ledger.reconciliations_list",
                avertissement=(None if errors == [al.RECONCILIATION_NOT_FOUND]
                               else "abandon")))
        return render_template(
            "administration/reconciliation_worksheet.html",
            **_worksheet_context(current), errors=errors, **_labels(),
        ), 400
    return redirect_after_post(url_for("admin_ledger.reconciliations_list"))



# ── Bank statement uploads ─────────────────────────────────────────────────


@admin_bp.route("/conciliations/<rec_id>/releve/televersement", methods=["POST"])
@login_required
def reconciliation_statement_session(rec_id: str):
    return releve_routes.session(rc.ADMIN, rec_id)


@admin_bp.route("/conciliations/<rec_id>/releve", methods=["POST"])
@login_required
def reconciliation_statement_finalize(rec_id: str):
    return releve_routes.finalize(rc.ADMIN, rec_id)


@admin_bp.route("/conciliations/<rec_id>/releve/retirer", methods=["POST"])
@login_required
def reconciliation_statement_remove(rec_id: str):
    return releve_routes.remove(rc.ADMIN, rec_id)


@admin_bp.route("/conciliations/<rec_id>/releve", methods=["GET"])
@login_required
def reconciliation_statement_consult(rec_id: str):
    return releve_routes.consult(rc.ADMIN, rec_id)


# ── Exports ────────────────────────────────────────────────────────────────

_CSV_COLUMNS = [
    ("date", "Date"),
    ("counterparty", "Fournisseur / Source"),
    ("nature", "Nature"),
    ("categorie", "Catégorie"),
    ("supplier_invoice_ref", "N° facture fournisseur"),
    ("n_ref", "N/Réf"),
    ("mode", "Mode"),
    ("statut", "Statut"),
    ("net", "Net"),
    ("tps", "TPS"),
    ("tvq", "TVQ"),
    ("recette", "Recette"),
    ("debours", "Déboursé"),
    ("solde", "Solde"),
    ("description", "Description"),
]
_CENTS_KEYS = ["net", "tps", "tvq", "recette", "debours", "solde"]


def _ventilation_signed(tx: dict) -> tuple:
    """Return signed `(net, tps, tvq)` cents (negative on reversals/refunds) or Nones."""
    if tx.get("kind") not in al.CATEGORY_KINDS + (al.REVERSAL_KIND,):
        return None, None, None
    n, g, q = (
        int(tx.get(k) or 0)
        for k in ("net_amount", "gst_amount", "qst_amount")
    )
    if not (n or g or q):
        return None, None, None
    sign = 1 if tx.get("direction") == "déboursé" else -1
    return sign * n, sign * g, sign * q


def _export_rows(txs: list[dict], soldes, *, include_account: bool = False) -> list[dict]:
    """Project entries for CSV export; leave `solde` blank when filtered or truncated."""
    out = []
    for i, tx in enumerate(txs):
        d = al._as_utc(tx.get("date"))
        s = d.strftime("%Y-%m-%d") if isinstance(d, datetime) else ""
        if tx.get("status") == "en_circulation":
            s = f"{s} *"
        direction = tx.get("direction", "")
        amount = int(tx.get("amount") or 0)
        net, tps, tvq = _ventilation_signed(tx)
        row = {
            "date": s,
            "counterparty": tx.get("counterparty", ""),
            "nature": KIND_LABELS.get(tx.get("kind", ""), tx.get("kind", "")),
            "categorie": ADMIN_CATEGORY_LABELS.get(tx.get("category") or "", ""),
            "supplier_invoice_ref": tx.get("supplier_invoice_ref", ""),
            "n_ref": tx.get("dossier_file_number", ""),
            "mode": METHOD_LABELS.get(tx.get("method", ""), tx.get("method", "")),
            "statut": TX_STATUS_LABELS.get(tx.get("status", ""), tx.get("status", "")),
            "net": net,
            "tps": tps,
            "tvq": tvq,
            "recette": amount if direction == "recette" else None,
            "debours": amount if direction == "déboursé" else None,
            "solde": soldes[i] if soldes is not None else None,
            "description": tx.get("description", ""),
        }
        if include_account:
            row["account_name"] = tx.get("_account_name", "")
        out.append(row)
    return out


def _journal_period_label(date_from, date_to) -> str:
    if date_from and date_to:
        return (f"Période du {date_from.strftime('%Y-%m-%d')} "
                f"au {date_to.strftime('%Y-%m-%d')}")
    if date_from:
        return f"À compter du {date_from.strftime('%Y-%m-%d')}"
    if date_to:
        return f"Jusqu'au {date_to.strftime('%Y-%m-%d')}"
    return "Depuis l'ouverture du compte"


def _account_line(account: dict) -> str:
    """Format masked account header line (name — institution — ••••last4)."""
    parts = [account.get("name", "") or "Compte d'administration"]
    if account.get("institution"):
        parts.append(account["institution"])
    if account.get("account_number_last4"):
        parts.append(f"••••{account['account_number_last4']}")
    return " — ".join(parts)


@admin_bp.route("/export/<fmt>")
@login_required
def journal_export(fmt: str):
    account_id = request.args.get("account_id", "").strip()
    is_all_accounts = account_id == ALL_ACCOUNTS_FILTER
    accounts: list[dict] = []
    account = None
    if is_all_accounts:
        accounts = al.list_accounts()
        if not accounts:
            return "Aucun compte", 404
    else:
        account = al.get_account(account_id) if account_id else None
        if account is None:
            accounts = al.list_accounts()
            if not accounts:
                return "Aucun compte", 404
            account = accounts[0]
            account_id = account["id"]
    status = request.args.get("status") or None
    kind = request.args.get("kind") or None
    category = request.args.get("category") or None
    date_from = _parse_date(request.args.get("date_from", ""))
    date_to = _parse_date(request.args.get("date_to", ""))
    if status not in VALID_TX_STATUSES:
        status = None
    if kind not in VALID_KINDS:
        kind = None
    if category not in ADMIN_EXPENSE_CATEGORIES:
        category = None

    if fmt == "pdf":
        return _journal_pdf(account, account_id, date_from, date_to, accounts=accounts)
    if fmt != "csv":
        return "Format non supporté", 400

    if is_all_accounts:
        rows = []
        truncated = False
        for a in accounts:
            try:
                part, part_trunc = al.list_register(a["id"], date_from, date_to)
            except Exception:
                log_unexpected("admin combined register read failed",
                               account_id=a["id"])
                return "Lecture du registre impossible. Réessayez.", 503
            truncated = truncated or part_trunc
            for r in part:
                r["_account_name"] = a.get("name", "")
            rows.extend(part)
        rows.sort(key=_combined_sort_key)
        soldes = None
    else:
        try:
            rows, truncated = al.list_register(account_id, date_from, date_to)
        except Exception:
            log_unexpected("admin register read failed")
            return "Lecture du registre impossible. Réessayez.", 503
        filtered = bool(status or kind or category)
        soldes = None
        if not filtered and not truncated:
            try:
                opening, _had = (
                    al.opening_ledger_balance(account_id, date_from)
                    if date_from is not None else (0, False)
                )
                soldes = al.running_balances(rows, opening=opening)
            except Exception:
                log_unexpected("admin export balance computation failed")
                soldes = None
    if status:
        rows = [r for r in rows if r.get("status") == status]
        soldes = None
    if kind:
        rows = [r for r in rows if r.get("kind") == kind]
        soldes = None
    if category:
        rows = [r for r in rows if r.get("category") == category]
        soldes = None

    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    log_admin_ledger_event("admin_export", format="csv", account_id=account_id,
                           row_count=len(rows))
    from utils.export_csv import export_csv

    export_rows = _export_rows(rows, soldes, include_account=is_all_accounts)
    if truncated:
        # Flag truncated CSV exports explicitly.
        export_rows.append({
            "date": "AVERTISSEMENT",
            "counterparty": (
                "Registre tronqué — cette exportation ne couvre pas toute "
                "la période demandée."
            ),
        })
    columns = (
        [("account_name", "Compte"), *_CSV_COLUMNS]
        if is_all_accounts else _CSV_COLUMNS
    )
    suffix = "tous_" if is_all_accounts else ""
    return export_csv(
        rows=export_rows, columns=columns,
        filename=f"journal_administration_{suffix}{day}.csv",
        cents_fields=_CENTS_KEYS,
    )


def _journal_pdf(account: Optional[dict], account_id: str, date_from, date_to,
                 *, accounts: Optional[list[dict]] = None):
    """Render legal-landscape PDF journal (ignores content filters; degrades with notice)."""
    from utils.admin_journal_pdf import build_admin_journal_pdf

    is_all_accounts = account is None
    notices: list[str] = []
    if is_all_accounts:
        txs = []
        truncated = False
        read_failed = False
        for a in (accounts or []):
            try:
                part, part_trunc = al.list_register(
                    a["id"], date_from=date_from, date_to=date_to,
                )
            except Exception:
                log_unexpected("admin combined register read failed",
                               account_id=a["id"])
                read_failed = True
                break
            truncated = truncated or part_trunc
            for r in part:
                r["_account_name"] = a.get("name", "")
            txs.extend(part)
        if read_failed:
            txs, truncated = [], False
            notices.append(
                "AVERTISSEMENT : les inscriptions d'un compte n'ont pas pu être "
                "lues. Ce document est INCOMPLET — ne l'utilisez pas comme registre."
            )
        else:
            txs.sort(key=_combined_sort_key)
    else:
        try:
            txs, truncated = al.list_register(account_id, date_from=date_from, date_to=date_to)
        except Exception:
            log_unexpected("admin register read failed")
            txs, truncated = [], False
            notices.append(
                "AVERTISSEMENT : les inscriptions n'ont pas pu être lues. Ce "
                "document ne contient AUCUNE inscription — cela ne signifie "
                "pas que la période est vide. Ne l'utilisez pas comme registre."
            )

    opening_cents = None
    opening_label = ""
    soldes = None
    if is_all_accounts:
        notices.append(
            "Vue combinée (Opérations et Carte de crédit) : la colonne « Solde » "
            "est laissée vide par nature ; consultez le journal de chaque compte "
            "pour le solde courant."
        )
    elif not truncated:
        try:
            if date_from is not None:
                carried, had_prior = al.opening_ledger_balance(account_id, date_from)
                opening_cents = carried
                opening_label = (
                    f"SOLDE REPORTÉ AU {date_from.strftime('%Y-%m-%d')}"
                    if had_prior else
                    f"SOLDE REPORTÉ AU {date_from.strftime('%Y-%m-%d')} — "
                    "aucune inscription antérieure"
                )
            else:
                carried = 0
            soldes = al.running_balances(txs, opening=carried)
        except Exception:
            log_unexpected("admin opening balance read failed")
            notices.append(
                "Avertissement : le solde reporté n'a pas pu être établi. "
                "Les inscriptions ci-dessous sont complètes, mais la colonne "
                "« Solde » est laissée vide."
            )
    if truncated:
        notices.append(
            "Avertissement : le registre a été tronqué — cette feuille ne "
            "couvre pas toute la période demandée."
        )

    rows = []
    for i, tx in enumerate(txs):
        d = al._as_utc(tx.get("date"))
        objet = tx.get("counterparty", "")
        direction = tx.get("direction", "")
        amount = int(tx.get("amount") or 0)
        net, tps, tvq = _ventilation_signed(tx)
        cat_label = (ADMIN_CATEGORY_LABELS.get(tx.get("category") or "", "")
                     or KIND_LABELS.get(tx.get("kind", ""), tx.get("kind", "")))
        if is_all_accounts and tx.get("_account_name"):
            cat_label = f"{cat_label} [{tx['_account_name']}]"
        rows.append({
            "date": d.strftime("%Y-%m-%d") if isinstance(d, datetime) else "",
            "counterparty": objet,
            # Sheet lacks a Type column; non-expense rows carry kind here.
            "categorie": cat_label,
            "facture": tx.get("supplier_invoice_ref", "") or tx.get("invoice_number", ""),
            "net": net,
            "tps": tps,
            "tvq": tvq,
            "recette": amount if direction == "recette" else None,
            "debours": amount if direction == "déboursé" else None,
            "solde": soldes[i] if soldes is not None else None,
            "en_circulation": tx.get("status") == "en_circulation",
        })

    # Signed ventilation nets reversals/refunds out of CTI/RTI totals.
    tps_total = sum(r["tps"] or 0 for r in rows)
    tvq_total = sum(r["tvq"] or 0 for r in rows)

    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    log_admin_ledger_event("admin_export", format="pdf", account_id=account_id,
                           row_count=len(rows))
    account_line = (
        "Tous les comptes (Opérations + Carte de crédit)"
        if is_all_accounts else _account_line(account)
    )
    suffix = "tous_" if is_all_accounts else ""
    return build_admin_journal_pdf(
        rows,
        account_line=account_line,
        period=_journal_period_label(date_from, date_to),
        filename=f"journal_administration_{suffix}{day}.pdf",
        opening_cents=opening_cents,
        opening_label=opening_label,
        tps_total=tps_total,
        tvq_total=tvq_total,
        notices=notices,
    )
